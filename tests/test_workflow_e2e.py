from __future__ import annotations

import base64
from datetime import date
from decimal import Decimal
import hashlib
import io
from typing import Optional
import uuid

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pikepdf
from PIL import Image, ImageDraw, ImageFilter
import pytest
from sqlalchemy import select

from backend.app.adapters.ocr_base import MockOCRProvider, OCRExtractionResult
from backend.app.adapters.storage import InMemoryStorageBackend
from backend.app.db.models import (
    AuditLog,
    Client,
    ClientLedger,
    DocumentRequest,
    ExtractedTransaction,
    WebhookEvent,
)
from backend.app.db.schemas import ClientTier, DocType, ErrorCode, RequestStatus
from backend.app.db.session import get_db
from backend.app.graph.node_map_ledgers import SUSPENSE_LEDGER_NAME
from backend.app.graph.node_preflight import DUPLICATE_FILE_MESSAGE
from backend.app.graph.workflow import build_document_workflow
from backend.app.main import MediaDownloader, create_app
from backend.app.services.debounce import (
    InMemoryBurstDebouncer,
    format_combined_burst_reply,
)


def make_text_pdf(pages_text: list[str], *, password: Optional[str] = None) -> bytes:
    """Build a genuine multi-page readable PDF with text layer via pikepdf."""
    pdf = pikepdf.new()
    font_dict = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica,
    )
    resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font_dict))

    for text in pages_text:
        page = pdf.add_blank_page(page_size=(595, 842))
        escaped = (
            text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        )
        lines = escaped.splitlines() or [escaped]
        stream_parts = ["BT", "/F1 11 Tf", "50 780 Td", "14 TL"]
        for idx, ln in enumerate(lines):
            if idx == 0:
                stream_parts.append(f"({ln}) Tj")
            else:
                stream_parts.append(f"T* ({ln}) Tj")
        stream_parts.append("ET")
        content_bytes = "\n".join(stream_parts).encode("latin-1", errors="replace")
        page.obj[pikepdf.Name.Resources] = resources
        page.obj[pikepdf.Name.Contents] = pdf.make_stream(content_bytes)

    out = io.BytesIO()
    if password is not None:
        pdf.save(
            out,
            encryption=pikepdf.Encryption(owner=f"{password}_own", user=password, R=6),
        )
    else:
        pdf.save(out)
    return out.getvalue()


def make_blurry_image_bytes() -> bytes:
    img = Image.new("L", (800, 1000), color=255)
    draw = ImageDraw.Draw(img)
    for y in range(50, 900, 40):
        draw.text((50, y), "TAX INVOICE 27AABCU9603R1ZM Rs 11800", fill=0)
    blurry = img.filter(ImageFilter.GaussianBlur(radius=6))
    buf = io.BytesIO()
    blurry.save(buf, format="PNG")
    return buf.getvalue()


def make_sharp_image_bytes() -> bytes:
    img = Image.new("L", (800, 1000), color=255)
    draw = ImageDraw.Draw(img)
    for y in range(50, 900, 40):
        draw.text((50, y), "TAX INVOICE 27AABCU9603R1ZM Rs 11800", fill=0)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_e2e_happy_path_encrypted_gst_invoice_verified(
    db_session, memory_storage, fernet_key
):
    client = Client(
        name="Apex Manufacturing Pvt Ltd",
        gstin="27AAACC1206D1Z5",
        pan="AAACC1206D",
        dob_or_incorp_date=date(2015, 6, 12),
        tier=ClientTier.SMB.value,
    )
    db_session.add(client)
    await db_session.flush()

    vendor_ledger = ClientLedger(
        client_id=client.id,
        ledger_name="Bharat Logistics Pvt Ltd",
        ledger_group="Sundry Creditors",
        gstin="27AABCU9603R1ZM",
    )
    cgst_ledger = ClientLedger(
        client_id=client.id,
        ledger_name="Input CGST",
        ledger_group="Duties & Taxes",
    )
    sgst_ledger = ClientLedger(
        client_id=client.id,
        ledger_name="Input SGST",
        ledger_group="Duties & Taxes",
    )
    db_session.add_all([vendor_ledger, cgst_ledger, sgst_ledger])

    doc_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        error_codes=[],
    )
    db_session.add(doc_req)
    await db_session.flush()

    pdf_bytes = make_text_pdf(
        [
            "TAX INVOICE\nInvoice No: BL-2026-091\nSupplier GSTIN: 27AABCU9603R1ZM\n"
            "Buyer GSTIN: 27AAACC1206D1Z5\nTaxable Value 10,000.00 CGST 900.00 SGST 900.00"
        ],
        password="AAACC1206D",  # PAN rule unlocks!
    )
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/bl_inv.pdf", pdf_bytes
    )

    ocr = MockOCRProvider(
        by_doc_type={
            DocType.GST_PURCHASE_INVOICE.value: {
                "Tax Invoice No": "BL-2026-091",
                "Dated": "14/04/2026",
                "Supplier Name": "Bharat Logistics Pvt Ltd",
                "GSTIN/UIN": "27AABCU9603R1ZM",
                "Buyer GSTIN": "27AAACC1206D1Z5",
                "Assessable Value": "₹ 10,000.00",
                "Central Tax": "₹ 900.00",
                "State Tax": "₹ 900.00",
                "Round Off": "0.00",
                "Net Payable": "₹ 11,800.00",
                "items": [
                    {
                        "Item": "Freight Delivery",
                        "Qty": "2",
                        "Rate": "₹ 5,000.00",
                        "Disc": "0",
                        "Line Total": "₹ 10,000.00",
                    }
                ],
            }
        }
    )

    workflow = build_document_workflow(
        db_session=db_session,
        storage=memory_storage,
        ocr_provider=ocr,
        fernet_key=fernet_key,
    )

    result = await workflow.ainvoke(
        {
            "request_id": str(doc_req.id),
            "client_id": str(client.id),
            "client_profile": {
                "id": str(client.id),
                "name": client.name,
                "gstin": client.gstin,
                "pan": client.pan,
                "dob_or_incorp_date": client.dob_or_incorp_date.isoformat(),
                "tier": client.tier,
            },
            "filing_period": "2026-04",
            "doc_type": DocType.GST_PURCHASE_INVOICE.value,
            "expected_doc_type": DocType.GST_PURCHASE_INVOICE.value,
            "raw_file_uri": raw_uri,
        }
    )

    assert result["status"] == RequestStatus.VERIFIED.value
    assert result["errors"] == []
    assert result["has_unresolved_new_vendor"] is False
    assert result["is_pdf_unlocked"] is True

    await db_session.refresh(doc_req)
    assert doc_req.status == RequestStatus.VERIFIED.value
    assert doc_req.file_sha256 is not None

    txns = (
        await db_session.execute(
            select(ExtractedTransaction).where(ExtractedTransaction.request_id == doc_req.id)
        )
    ).scalars().all()
    assert len(txns) == 1
    assert txns[0].mapped_ledger_id == vendor_ledger.id
    assert txns[0].is_new_vendor is False
    assert txns[0].canonical_json["tax_ledgers"]["cgst"] == "Input CGST"
    assert txns[0].canonical_json["tax_ledgers"]["sgst"] == "Input SGST"


@pytest.mark.asyncio
async def test_e2e_duplicate_file_rejection(db_session, memory_storage):
    client = Client(name="Duplicate Tester", pan="BBBBB1111C")
    db_session.add(client)
    await db_session.flush()

    pdf_bytes = make_text_pdf(["TAX INVOICE\nInvoice No: DUP-001\nGSTIN: 27AABCU9603R1ZM"])
    file_sha = hashlib.sha256(pdf_bytes).hexdigest()

    existing_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.VERIFIED.value,
        file_sha256=file_sha,
        error_codes=[],
    )
    new_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        error_codes=[],
    )
    db_session.add_all([existing_req, new_req])
    await db_session.flush()

    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/dup.pdf", pdf_bytes
    )
    replies: list[tuple[str, str]] = []

    async def mock_send(cid: str, msg: str) -> None:
        replies.append((cid, msg))

    workflow = build_document_workflow(
        db_session=db_session,
        storage=memory_storage,
        ocr_provider=MockOCRProvider(),
        send_client_message=mock_send,
    )
    result = await workflow.ainvoke(
        {
            "request_id": str(new_req.id),
            "client_id": str(client.id),
            "filing_period": "2026-04",
            "doc_type": DocType.GST_PURCHASE_INVOICE.value,
            "raw_file_uri": raw_uri,
        }
    )

    assert result["halt"] is True
    assert result["halt_reason"] == ErrorCode.ERR_DUPLICATE_FILE.value
    assert result["client_reply_message"] == DUPLICATE_FILE_MESSAGE
    assert replies == [(str(client.id), DUPLICATE_FILE_MESSAGE)]


@pytest.mark.asyncio
async def test_e2e_blurry_and_blank_scan_rejection(db_session, memory_storage):
    client = Client(name="Blurry Tester", pan="CCCCC2222D")
    db_session.add(client)
    await db_session.flush()

    doc_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        error_codes=[],
    )
    db_session.add(doc_req)
    await db_session.flush()

    blurry_bytes = make_blurry_image_bytes()
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/blurry.png", blurry_bytes, content_type="image/png"
    )
    replies: list[tuple[str, str]] = []

    async def mock_send(cid: str, msg: str) -> None:
        replies.append((cid, msg))

    workflow = build_document_workflow(
        db_session=db_session,
        storage=memory_storage,
        ocr_provider=MockOCRProvider(),
        send_client_message=mock_send,
    )
    result = await workflow.ainvoke(
        {
            "request_id": str(doc_req.id),
            "client_id": str(client.id),
            "filing_period": "2026-04",
            "doc_type": DocType.GST_PURCHASE_INVOICE.value,
            "raw_file_uri": raw_uri,
        }
    )

    assert result["halt"] is True
    assert result["halt_reason"] == ErrorCode.ERR_UNREADABLE_SCAN.value
    assert result["status"] == RequestStatus.PENDING.value
    assert len(replies) == 1
    assert "blurry" in replies[0][1].lower()
    await db_session.refresh(doc_req)
    assert doc_req.status == RequestStatus.PENDING.value
    assert any(e["code"] == ErrorCode.ERR_UNREADABLE_SCAN.value for e in doc_req.error_codes)

    # Also verify blank PDF page is rejected in Node 2
    from tests.conftest import make_sample_pdf

    blank_pdf = make_sample_pdf(password=None)
    blank_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/blank.pdf", blank_pdf
    )
    blank_res = await workflow.ainvoke(
        {
            "request_id": str(doc_req.id),
            "client_id": str(client.id),
            "filing_period": "2026-04",
            "doc_type": DocType.GST_PURCHASE_INVOICE.value,
            "raw_file_uri": blank_uri,
        }
    )
    assert blank_res["halt"] is True
    assert blank_res["halt_reason"] == ErrorCode.ERR_UNREADABLE_SCAN.value


@pytest.mark.asyncio
async def test_e2e_bank_math_mismatch_routes_to_needs_review(db_session, memory_storage):
    client = Client(name="Math Mismatch Co", pan="DDDDD3333E")
    db_session.add(client)
    await db_session.flush()

    doc_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type=DocType.BANK_STATEMENT.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        error_codes=[],
    )
    db_session.add(doc_req)
    await db_session.flush()

    stmt_pdf = make_text_pdf(
        [
            "Statement of Account\nOpening Balance 10000.00 Closing Balance 12000.00\n"
            "Narration Withdrawal Deposit Running Balance"
        ]
    )
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/bank_bad.pdf", stmt_pdf
    )

    ocr = MockOCRProvider(
        by_doc_type={
            DocType.BANK_STATEMENT.value: {
                "bank_name": "HDFC Bank",
                "statement_start_date": "01/04/2026",
                "statement_end_date": "30/04/2026",
                "opening_balance": "10,000.00",
                "closing_balance": "12,000.00",
                "rows": [
                    {
                        "Date": "03/04/2026",
                        "Narration": "Office Rent",
                        "Debit": "2,000.00",
                        "Credit": "",
                        "Balance": "8,000.00",
                    },
                    {
                        "Date": "16/04/2026",
                        "Narration": "Client Receipt",
                        "Debit": "",
                        "Credit": "4,000.00",
                        "Balance": "12,500.00",  # Corrupted! Expected 12,000.00
                    },
                ],
            }
        }
    )

    workflow = build_document_workflow(
        db_session=db_session,
        storage=memory_storage,
        ocr_provider=ocr,
    )
    result = await workflow.ainvoke(
        {
            "request_id": str(doc_req.id),
            "client_id": str(client.id),
            "filing_period": "2026-04",
            "doc_type": DocType.BANK_STATEMENT.value,
            "expected_doc_type": DocType.BANK_STATEMENT.value,
            "raw_file_uri": raw_uri,
        }
    )

    assert result["status"] == RequestStatus.NEEDS_REVIEW.value
    assert any(e["code"] == ErrorCode.ERR_ROW_BALANCE_MISMATCH.value for e in result["errors"])
    await db_session.refresh(doc_req)
    assert doc_req.status == RequestStatus.NEEDS_REVIEW.value


@pytest.mark.asyncio
async def test_e2e_new_vendor_routes_to_suspense_needs_review(db_session, memory_storage):
    client = Client(
        name="Alpha Retail LLP",
        gstin="27AAACC1206D1Z5",
        pan="AAACC1206D",
        tier=ClientTier.SMB.value,
    )
    db_session.add(client)
    await db_session.flush()

    doc_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        error_codes=[],
    )
    db_session.add(doc_req)
    await db_session.flush()

    pdf_bytes = make_text_pdf(
        [
            "TAX INVOICE\nInvoice No: NEW-88\nGSTIN: 29AAACW3775F1Z8\n"
            "Buyer GSTIN: 27AAACC1206D1Z5\nTaxable Value 5000 IGST 900"
        ]
    )
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/new_vendor.pdf", pdf_bytes
    )

    ocr = MockOCRProvider(
        by_doc_type={
            DocType.GST_PURCHASE_INVOICE.value: {
                "Invoice No": "NEW-88",
                "Invoice Date": "20/04/2026",
                "Vendor Name": "Brand New SaaS India Pvt Ltd",
                "GSTIN": "29AAACW3775F1Z8",
                "Buyer GSTIN": "27AAACC1206D1Z5",
                "Taxable Value": "5,000.00",
                "IGST": "900.00",
                "Grand Total": "5,900.00",
            }
        }
    )

    workflow = build_document_workflow(
        db_session=db_session,
        storage=memory_storage,
        ocr_provider=ocr,
    )
    result = await workflow.ainvoke(
        {
            "request_id": str(doc_req.id),
            "client_id": str(client.id),
            "client_profile": {
                "id": str(client.id),
                "name": client.name,
                "gstin": client.gstin,
                "tier": client.tier,
            },
            "filing_period": "2026-04",
            "doc_type": DocType.GST_PURCHASE_INVOICE.value,
            "expected_doc_type": DocType.GST_PURCHASE_INVOICE.value,
            "raw_file_uri": raw_uri,
        }
    )

    assert result["validation_result"]["is_valid"] is True
    assert result["errors"] == []
    assert result["has_unresolved_new_vendor"] is True
    assert result["status"] == RequestStatus.NEEDS_REVIEW.value

    txns = (
        await db_session.execute(
            select(ExtractedTransaction).where(ExtractedTransaction.request_id == doc_req.id)
        )
    ).scalars().all()
    assert len(txns) == 1
    assert txns[0].is_new_vendor is True
    assert txns[0].mapped_ledger_id is None
    assert txns[0].canonical_json["mapped_ledger_name"] == SUSPENSE_LEDGER_NAME


@pytest.mark.asyncio
async def test_e2e_multi_bill_pdf_splitter_creates_child_requests(
    db_session, memory_storage
):
    client = Client(
        name="MultiBill Buyer",
        gstin="27AAACC1206D1Z5",
        pan="AAACC1206D",
        tier=ClientTier.SMB.value,
    )
    db_session.add(client)
    await db_session.flush()

    db_session.add(
        ClientLedger(
            client_id=client.id,
            ledger_name="Known Supplier A",
            ledger_group="Sundry Creditors",
            gstin="27AABCU9603R1ZM",
        )
    )
    parent_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type=DocType.GST_PURCHASE_INVOICE.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        error_codes=[],
    )
    db_session.add(parent_req)
    await db_session.flush()

    bundled_pdf = make_text_pdf(
        [
            "TAX INVOICE\nInvoice No: INV-A101\nGSTIN: 27AABCU9603R1ZM\nBuyer GSTIN: 27AAACC1206D1Z5",
            "TAX INVOICE\nInvoice No: INV-B202\nGSTIN: 29AAACW3775F1Z8\nBuyer GSTIN: 27AAACC1206D1Z5",
        ]
    )
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/bundled.pdf", bundled_pdf
    )

    def split_ocr_fn(file_bytes: bytes, doc_type: str, filename: str) -> dict:
        from pypdf import PdfReader

        txt = PdfReader(io.BytesIO(file_bytes)).pages[0].extract_text()
        if "INV-A101" in txt:
            return {
                "Invoice No": "INV-A101",
                "Invoice Date": "10/04/2026",
                "Vendor Name": "Known Supplier A",
                "GSTIN": "27AABCU9603R1ZM",
                "Buyer GSTIN": "27AAACC1206D1Z5",
                "Taxable Value": "1000.00",
                "CGST": "90.00",
                "SGST": "90.00",
                "Grand Total": "1180.00",
            }
        return {
            "Invoice No": "INV-B202",
            "Invoice Date": "12/04/2026",
            "Vendor Name": "Unknown Supplier B",
            "GSTIN": "29AAACW3775F1Z8",
            "Buyer GSTIN": "27AAACC1206D1Z5",
            "Taxable Value": "2000.00",
            "IGST": "360.00",
            "Grand Total": "2360.00",
        }

    workflow = build_document_workflow(
        db_session=db_session,
        storage=memory_storage,
        ocr_provider=MockOCRProvider(extractor_fn=split_ocr_fn),
    )
    result = await workflow.ainvoke(
        {
            "request_id": str(parent_req.id),
            "client_id": str(client.id),
            "client_profile": {
                "id": str(client.id),
                "name": client.name,
                "gstin": client.gstin,
                "tier": client.tier,
            },
            "filing_period": "2026-04",
            "doc_type": DocType.GST_PURCHASE_INVOICE.value,
            "expected_doc_type": DocType.GST_PURCHASE_INVOICE.value,
            "raw_file_uri": raw_uri,
        }
    )

    assert len(result["child_requests"]) == 2
    assert result["child_requests"][0]["status"] == RequestStatus.VERIFIED.value
    assert result["child_requests"][1]["status"] == RequestStatus.NEEDS_REVIEW.value
    assert result["child_requests"][1]["has_unresolved_new_vendor"] is True
    assert result["status"] == RequestStatus.NEEDS_REVIEW.value

    child_rows = (
        await db_session.execute(
            select(DocumentRequest).where(DocumentRequest.parent_request_id == parent_req.id)
        )
    ).scalars().all()
    assert len(child_rows) == 2


@pytest.mark.asyncio
async def test_e2e_wrong_doc_type_flagged(db_session, memory_storage):
    client = Client(name="Wrong Doc Co", pan="EEEEE4444F")
    db_session.add(client)
    await db_session.flush()

    doc_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type=DocType.BANK_STATEMENT.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        error_codes=[],
    )
    db_session.add(doc_req)
    await db_session.flush()

    receipt_pdf = make_text_pdf(["CASH MEMO / RECEIPT\nPaid To: City Cab\nFare: Rs 450.00"])
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/cab.pdf", receipt_pdf
    )
    ocr = MockOCRProvider(
        by_doc_type={
            DocType.SIMPLE_RECEIPT.value: {
                "receipt_no": "CAB-1",
                "receipt_date": "11/04/2026",
                "merchant_name": "City Cab",
                "amount": "450.00",
                "total_amount": "450.00",
            }
        }
    )
    workflow = build_document_workflow(
        db_session=db_session,
        storage=memory_storage,
        ocr_provider=ocr,
    )
    result = await workflow.ainvoke(
        {
            "request_id": str(doc_req.id),
            "client_id": str(client.id),
            "filing_period": "2026-04",
            "doc_type": DocType.BANK_STATEMENT.value,
            "expected_doc_type": DocType.BANK_STATEMENT.value,
            "raw_file_uri": raw_uri,
        }
    )
    assert result["status"] == RequestStatus.NEEDS_REVIEW.value
    assert any(e["code"] == ErrorCode.ERR_WRONG_DOC_TYPE.value for e in result["errors"])


class MockMediaDownloader(MediaDownloader):
    def __init__(self, payloads: dict[str, tuple[bytes, str]]) -> None:
        self.payloads = payloads
        self.downloaded_ids: list[str] = []

    async def download_whatsapp_media(
        self, media_id: Optional[str] = None, media_url: Optional[str] = None
    ) -> tuple[bytes, str]:
        key = media_id or media_url or ""
        self.downloaded_ids.append(key)
        return self.payloads[key]

    async def download_url(self, url: str) -> bytes:
        return self.payloads[url][0]


@pytest.mark.asyncio
async def test_webhooks_whatsapp_and_email_idempotency_s3_and_60s_debounce(
    db_session, memory_storage
):
    client = Client(
        name="Webhook Client",
        whatsapp_number="+91 9876543210",
        email="finance@webhookclient.in",
        pan="FFFFF5555G",
    )
    db_session.add(client)
    await db_session.flush()

    pending_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type=DocType.BANK_STATEMENT.value,
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        error_codes=[],
    )
    db_session.add(pending_req)
    await db_session.flush()

    img1 = make_sharp_image_bytes()
    img2 = make_sharp_image_bytes()
    pdf_email = make_text_pdf(["TAX INVOICE\nInvoice No: EM-1\nGSTIN: 27AABCU9603R1ZM"])

    debouncer = InMemoryBurstDebouncer(ttl_seconds=60)
    downloader = MockMediaDownloader(
        {
            "media_001": (img1, "image/png"),
            "media_002": (img2, "image/png"),
        }
    )
    dispatched: list[dict] = []
    scheduled_debounces: list[tuple[str, int]] = []

    app = create_app(
        storage_dep=lambda: memory_storage,
        debouncer_dep=lambda: debouncer,
        downloader_dep=lambda: downloader,
        pipeline_dispatcher=lambda p: dispatched.append(p),
        debounce_scheduler=lambda cid, ttl: scheduled_debounces.append((cid, ttl)),
    )

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        # Verify WhatsApp GET challenge
        v_resp = await ac.get(
            "/webhooks/whatsapp",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "ca_verify_token",
                "hub.challenge": "123456",
            },
        )
        assert v_resp.status_code == 200
        assert v_resp.text == "123456"

        # First WhatsApp upload
        wa_payload_1 = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "id": "wamid.MSG001",
                                        "from": "919876543210",
                                        "filing_period": "2026-04",
                                        "type": "image",
                                        "image": {
                                            "id": "media_001",
                                            "mime_type": "image/png",
                                            "filename": "bill_page1.png",
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
        r1 = await ac.post("/webhooks/whatsapp", json=wa_payload_1)
        assert r1.status_code == 200
        assert r1.json()["status"] == "accepted"
        assert len(r1.json()["dispatched"]) == 1
        s3_uri_1 = r1.json()["dispatched"][0]["raw_file_uri"]
        assert s3_uri_1.startswith(f"s3://test-ca-docs/raw/{client.id}/2026-04/")
        assert await memory_storage.exists(s3_uri_1)

        # Duplicate WhatsApp webhook (same provider_message_id) -> 200 OK, ignored!
        r_dup = await ac.post("/webhooks/whatsapp", json=wa_payload_1)
        assert r_dup.status_code == 200
        assert r_dup.json()["status"] == "duplicate_ignored"
        assert len(dispatched) == 1

        # Rapid second WhatsApp upload within 60s burst
        wa_payload_2 = {
            "messages": [
                {
                    "id": "wamid.MSG002",
                    "from": "919876543210",
                    "filing_period": "2026-04",
                    "type": "image",
                    "image": {
                        "id": "media_002",
                        "mime_type": "image/png",
                        "filename": "bill_page2.png",
                    },
                }
            ]
        }
        r2 = await ac.post("/webhooks/whatsapp", json=wa_payload_2)
        assert r2.status_code == 200
        assert r2.json()["dispatched"][0]["debounce_count"] == 2

        # Email webhook upload + idempotency
        email_payload = {
            "provider_message_id": "email.MSG003",
            "from_email": "FINANCE@webhookclient.in",
            "filing_period": "2026-04",
            "attachments": [
                {
                    "filename": "gst_inv.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(pdf_email).decode("ascii"),
                }
            ],
        }
        r_email = await ac.post("/webhooks/email", json=email_payload)
        assert r_email.status_code == 200
        assert r_email.json()["status"] == "accepted"
        assert r_email.json()["dispatched"][0]["debounce_count"] == 3

        r_email_dup = await ac.post("/webhooks/email", json=email_payload)
        assert r_email_dup.status_code == 200
        assert r_email_dup.json()["status"] == "duplicate_ignored"

    # Verify client.last_inbound_message_at updated
    await db_session.refresh(client)
    assert client.last_inbound_message_at is not None

    # Verify no expiring URLs passed to background worker (only s3:// URIs!)
    assert len(dispatched) == 3
    for item in dispatched:
        assert item["raw_file_uri"].startswith("s3://")

    # Verify Redis burst debounce TTL and combined reply
    assert await debouncer.get_ttl(str(client.id)) == 60
    assert scheduled_debounces == [(str(client.id), 60)] * 3
    bucket_items = await debouncer.pop_all(str(client.id))
    assert len(bucket_items) == 3
    combined_msg = format_combined_burst_reply(bucket_items)
    assert "Received 3 files" in combined_msg
    assert "bill_page1.png" in combined_msg

    # Verify webhook_events rows persisted
    ev_rows = (await db_session.execute(select(WebhookEvent))).scalars().all()
    assert {e.provider_message_id for e in ev_rows} == {
        "wamid.MSG001",
        "wamid.MSG002",
        "email.MSG003",
    }
