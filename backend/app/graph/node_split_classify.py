from __future__ import annotations

from datetime import date
import hashlib
import io
import re
from typing import Any, Optional
import uuid

import pikepdf
from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.adapters.storage import StorageBackend
from backend.app.db.models import AuditLog, DocumentRequest
from backend.app.db.schemas import DocType, ErrorCode, RequestStatus
from backend.app.graph.state import DocumentState


INVOICE_HEADER_RE = re.compile(r"(?i)\b(?:tax\s+invoice|invoice\s+no|original\s+for\s+recipient)\b")
INVOICE_NO_RE = re.compile(
    r"(?i)(?:tax\s+invoice\s+no|invoice\s+no|inv\s*no\.?|bill\s*no\.?)\s*[:#-]?\s*([A-Z0-9][A-Z0-9/_-]{1,})"
)

BANK_SIGNALS_RE = re.compile(
    r"(?i)\b(?:opening\s+balance|closing\s+balance|running\s+balance|statement\s+of\s+account|account\s+statement|ifsc|narration|withdrawal\s+amt|deposit\s+amt)\b"
)
GST_SIGNALS_RE = re.compile(
    r"(?i)\b(?:tax\s+invoice|gstin|cgst|sgst|igst|hsn|sac|taxable\s+value|assessable\s+value)\b"
)
SALES_SIGNALS_RE = re.compile(r"(?i)\b(?:sales\s+invoice|bill\s+to|customer\s+gstin)\b")
RECEIPT_SIGNALS_RE = re.compile(
    r"(?i)\b(?:receipt|cash\s+memo|paid\s+to|merchant|pos|token\s+no|fare|cab\s+receipt)\b"
)
GSTIN_FINDER_RE = re.compile(r"\b([0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b")


def classify_document_text(
    text: str,
    *,
    client_gstin: Optional[str] = None,
    expected_doc_type: Optional[str] = None,
) -> str:
    """Deterministically classify document text into canonical DocType."""
    clean = (text or "").strip()
    if not clean:
        return expected_doc_type if expected_doc_type and expected_doc_type != DocType.UNKNOWN.value else DocType.UNKNOWN.value

    bank_hits = len(BANK_SIGNALS_RE.findall(clean))
    gst_hits = len(GST_SIGNALS_RE.findall(clean))
    receipt_hits = len(RECEIPT_SIGNALS_RE.findall(clean))

    if bank_hits >= 2 and bank_hits >= gst_hits:
        return DocType.BANK_STATEMENT.value

    if gst_hits >= 2 or (gst_hits >= 1 and GSTIN_FINDER_RE.search(clean)):
        # Distinguish Sales vs Purchase GST invoice
        if client_gstin:
            client_g = client_gstin.strip().upper()
            found_gstins = GSTIN_FINDER_RE.findall(clean.upper())
            if found_gstins:
                # First GSTIN on an Indian tax invoice normally belongs to Supplier/Seller
                if found_gstins[0] == client_g and (len(found_gstins) == 1 or found_gstins[1] != client_g):
                    return DocType.GST_SALES_INVOICE.value
                if len(found_gstins) >= 2 and found_gstins[1] == client_g:
                    return DocType.GST_PURCHASE_INVOICE.value

        if expected_doc_type == DocType.GST_SALES_INVOICE.value:
            return DocType.GST_SALES_INVOICE.value
        if SALES_SIGNALS_RE.search(clean) and "purchase" not in clean.lower():
            if expected_doc_type == DocType.GST_PURCHASE_INVOICE.value:
                return DocType.GST_PURCHASE_INVOICE.value
            if "sales invoice" in clean.lower():
                return DocType.GST_SALES_INVOICE.value
        return DocType.GST_PURCHASE_INVOICE.value

    if receipt_hits >= 1:
        return DocType.SIMPLE_RECEIPT.value

    return DocType.UNKNOWN.value


def detect_bill_page_groups(page_texts: list[str]) -> list[list[int]]:
    """Group PDF page indices into distinct documents/bills based on headers & invoice numbers."""
    if len(page_texts) <= 1:
        return [[0]] if page_texts else []

    combined = "\n".join(page_texts)
    # Never split multi-page bank statements across pages
    if len(BANK_SIGNALS_RE.findall(combined)) >= 2 and len(GST_SIGNALS_RE.findall(combined)) == 0:
        return [list(range(len(page_texts)))]

    groups: list[list[int]] = []
    current_group: list[int] = [0]
    current_inv_no: Optional[str] = None
    first_match = INVOICE_NO_RE.search(page_texts[0])
    if first_match:
        current_inv_no = first_match.group(1).strip().upper()

    for idx in range(1, len(page_texts)):
        txt = page_texts[idx]
        inv_match = INVOICE_NO_RE.search(txt)
        page_inv_no = inv_match.group(1).strip().upper() if inv_match else None
        has_tax_invoice_header = "tax invoice" in txt.lower()

        is_new_bill = False
        if page_inv_no and current_inv_no and page_inv_no != current_inv_no:
            is_new_bill = True
        elif has_tax_invoice_header and page_inv_no is None and "tax invoice" in page_texts[idx - 1].lower():
            is_new_bill = True
        elif has_tax_invoice_header and page_inv_no and current_inv_no is None:
            is_new_bill = True

        if is_new_bill:
            groups.append(current_group)
            current_group = [idx]
            current_inv_no = page_inv_no
        else:
            current_group.append(idx)
            if page_inv_no and not current_inv_no:
                current_inv_no = page_inv_no

    groups.append(current_group)
    return groups


def slice_pdf_pages(pdf_bytes: bytes, page_indices: list[int]) -> bytes:
    """Create a child PDF containing only the given 0-based `page_indices`."""
    with pikepdf.open(io.BytesIO(pdf_bytes)) as src_pdf:
        dst_pdf = pikepdf.new()
        for idx in page_indices:
            dst_pdf.pages.append(src_pdf.pages[idx])
        out = io.BytesIO()
        dst_pdf.save(out)
        return out.getvalue()


def _to_uuid(value: str | uuid.UUID | None) -> Optional[uuid.UUID]:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


async def split_classify_node(
    state: DocumentState,
    *,
    db_session: Optional[AsyncSession] = None,
    storage: Optional[StorageBackend] = None,
) -> DocumentState:
    """Node 3: Split bundled multi-bill PDFs into child requests & classify doc_type."""
    new_state: DocumentState = dict(state)
    errors = list(new_state.get("errors", []))
    audit_events = list(new_state.get("audit_events", []))

    file_bytes = new_state.get("file_bytes")
    client_profile = dict(new_state.get("client_profile") or {})
    client_gstin = client_profile.get("gstin")
    expected_doc_type = new_state.get("expected_doc_type")
    client_uuid = _to_uuid(new_state.get("client_id"))
    request_uuid = _to_uuid(new_state.get("request_id"))
    filing_period = new_state.get("filing_period", "")

    page_texts: list[str] = list(new_state.get("page_texts") or [])
    if not page_texts and file_bytes and file_bytes[:4] == b"%PDF":
        try:
            reader = PdfReader(io.BytesIO(file_bytes))
            page_texts = [(p.extract_text() or "").strip() for p in reader.pages]
        except Exception:
            page_texts = []

    raw_text = new_state.get("raw_text") or "\n---PAGE---\n".join(page_texts)
    new_state["raw_text"] = raw_text

    # Query open PENDING requests for mismatch verification
    open_pending_types: set[str] = set()
    parent_due_date = date.today()
    if db_session is not None and client_uuid is not None:
        stmt = select(DocumentRequest).where(
            DocumentRequest.client_id == client_uuid,
            DocumentRequest.filing_period == filing_period,
            DocumentRequest.status == RequestStatus.PENDING.value,
        )
        pending_reqs = (await db_session.execute(stmt)).scalars().all()
        open_pending_types = {r.doc_type for r in pending_reqs}
        if request_uuid is not None:
            curr_req = await db_session.get(DocumentRequest, request_uuid)
            if curr_req is not None:
                parent_due_date = curr_req.internal_due_date
                if not expected_doc_type and curr_req.doc_type:
                    expected_doc_type = curr_req.doc_type

    # 1. Check multi-bill PDF splitting
    if file_bytes and file_bytes[:4] == b"%PDF" and len(page_texts) > 1:
        page_groups = detect_bill_page_groups(page_texts)
        if len(page_groups) > 1:
            child_entries: list[dict[str, Any]] = []
            for child_idx, indices in enumerate(page_groups):
                child_bytes = slice_pdf_pages(file_bytes, indices)
                child_sha = hashlib.sha256(child_bytes).hexdigest()
                child_text = "\n".join(page_texts[i] for i in indices)
                child_doc_type = classify_document_text(
                    child_text,
                    client_gstin=client_gstin,
                    expected_doc_type=expected_doc_type,
                )
                child_req_id = uuid.uuid4()
                child_uri = f"raw/{new_state.get('client_id')}/{filing_period}/split_{child_req_id}.pdf"
                if storage is not None:
                    child_uri = await storage.put_bytes(
                        child_uri, child_bytes, content_type="application/pdf"
                    )

                if db_session is not None and client_uuid is not None:
                    db_session.add(
                        DocumentRequest(
                            id=child_req_id,
                            client_id=client_uuid,
                            parent_request_id=request_uuid,
                            filing_period=filing_period,
                            doc_type=child_doc_type,
                            internal_due_date=parent_due_date,
                            status=RequestStatus.RECEIVED.value,
                            raw_file_uri=child_uri,
                            unlocked_file_uri=child_uri,
                            file_sha256=child_sha,
                            error_codes=[],
                        )
                    )
                child_entries.append(
                    {
                        "request_id": str(child_req_id),
                        "client_id": new_state.get("client_id"),
                        "client_profile": client_profile,
                        "filing_period": filing_period,
                        "doc_type": child_doc_type,
                        "expected_doc_type": expected_doc_type,
                        "raw_file_uri": child_uri,
                        "unlocked_file_uri": child_uri,
                        "file_bytes": child_bytes,
                        "file_sha256": child_sha,
                        "raw_text": child_text,
                        "page_texts": [page_texts[i] for i in indices],
                        "split_index": child_idx,
                    }
                )

            if db_session is not None:
                if request_uuid is not None:
                    db_session.add(
                        AuditLog(
                            request_id=request_uuid,
                            action="PDF_SPLIT_MULTI_BILL",
                            actor="node_split_classify",
                            details={"child_count": len(child_entries)},
                        )
                    )
                await db_session.flush()

            audit_events.append(
                {
                    "action": "PDF_SPLIT_MULTI_BILL",
                    "actor": "node_split_classify",
                    "details": {"child_count": len(child_entries)},
                }
            )
            new_state["child_requests"] = child_entries
            new_state["doc_type"] = child_entries[0]["doc_type"]
            new_state["halt"] = False
            new_state["audit_events"] = audit_events
            return new_state

    # 2. Classify single document (use explicit state doc_type if text layer absent/image-only)
    classified = classify_document_text(
        raw_text,
        client_gstin=client_gstin,
        expected_doc_type=expected_doc_type or new_state.get("doc_type"),
    )
    if classified == DocType.UNKNOWN.value and not raw_text.strip() and new_state.get("doc_type"):
        # For scanned images without pre-OCR text, keep declared doc_type unless UNKNOWN
        classified = new_state["doc_type"]

    new_state["doc_type"] = classified
    new_state["child_requests"] = []

    # 3. Check UNKNOWN or mismatch against open PENDING requests
    wrong_type = False
    mismatch_reason = ""
    if classified == DocType.UNKNOWN.value:
        wrong_type = True
        mismatch_reason = "Could not classify document into a supported Indian CA document type"
    elif open_pending_types and classified not in open_pending_types:
        wrong_type = True
        mismatch_reason = (
            f"Classified document type '{classified}' does not match any open PENDING request "
            f"({sorted(open_pending_types)})"
        )
    elif (
        expected_doc_type
        and expected_doc_type != DocType.UNKNOWN.value
        and classified != expected_doc_type
        and (not open_pending_types or classified not in open_pending_types)
    ):
        wrong_type = True
        mismatch_reason = (
            f"Document classified as '{classified}', expected '{expected_doc_type}'"
        )

    if wrong_type:
        errors.append(
            {
                "code": ErrorCode.ERR_WRONG_DOC_TYPE.value,
                "row_index": None,
                "message": mismatch_reason,
            }
        )

    audit_events.append(
        {
            "action": "DOCUMENT_CLASSIFIED",
            "actor": "node_split_classify",
            "details": {"doc_type": classified, "wrong_doc_type": wrong_type},
        }
    )

    if db_session is not None and request_uuid is not None:
        doc_req = await db_session.get(DocumentRequest, request_uuid)
        if doc_req is not None and classified != DocType.UNKNOWN.value and not wrong_type:
            doc_req.doc_type = classified
        await db_session.flush()

    new_state["errors"] = errors
    new_state["halt"] = classified == DocType.UNKNOWN.value
    if new_state["halt"]:
        new_state["halt_reason"] = ErrorCode.ERR_WRONG_DOC_TYPE.value
    new_state["audit_events"] = audit_events
    return new_state
