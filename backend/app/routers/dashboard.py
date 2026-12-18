from __future__ import annotations

import base64
import csv
import io
import json
from pathlib import Path
from typing import Any, Literal, Optional
import uuid
import xml.etree.ElementTree as ET

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.adapters.gdrive import (
    ArchiveStorageAdapter,
    GoogleDriveArchiveAdapter,
    StorageArchiveAdapter,
    sanitize_client_name,
)
from backend.app.adapters.storage import StorageBackend, get_configured_storage
from backend.app.adapters.tally_xml import (
    SUSPENSE_LEDGER_NAME,
    TallyExportValidationError,
    TallyPrimeXMLExporter,
)
from backend.app.adapters.zoho_books import (
    MockZohoBooksClient,
    ZohoBooksAdapter,
    ZohoBooksClient,
)
from backend.app.config import get_settings
from backend.app.db.models import (
    AuditLog,
    Client,
    ClientLedger,
    DocumentRequest,
    ExtractedTransaction,
)
from backend.app.db.schemas import DocType, ErrorCode, RequestStatus, coerce_decimal
from backend.app.db.session import get_db
from backend.app.graph.node_map_ledgers import map_ledgers_node
from backend.app.graph.node_normalize import promote_column_aliases_verified
from backend.app.graph.node_route import to_json_safe
from backend.app.graph.node_validate_math import compute_txn_hash, validate_document_math
from backend.app.services.debounce import InMemoryBurstDebouncer
from backend.app.services.whatsapp_ingest import process_whatsapp_payload


SAMPLES_DIR = Path(__file__).resolve().parents[3] / "demo_samples"
_DEMO_DEBOUNCER = InMemoryBurstDebouncer(ttl_seconds=60)


router = APIRouter(prefix="/api", tags=["dashboard"])


def get_dashboard_storage() -> StorageBackend:
    return get_configured_storage()


def get_archive_adapter(
    storage: StorageBackend = Depends(get_dashboard_storage),
) -> ArchiveStorageAdapter:
    settings = get_settings()
    if settings.gdrive_credentials_json:
        return GoogleDriveArchiveAdapter()
    return StorageArchiveAdapter(storage)


def get_zoho_adapter() -> ZohoBooksAdapter:
    settings = get_settings()
    if settings.zoho_books_access_token and settings.zoho_books_org_id:
        return ZohoBooksClient()
    return MockZohoBooksClient()


class QuickCreateLedger(BaseModel):
    ledger_name: str = Field(..., min_length=1)
    ledger_group: str = Field(default="Sundry Creditors")
    gstin: Optional[str] = None
    assign_to_txn_id: Optional[str] = None


class RevalidateApproveBody(BaseModel):
    canonical_payload: dict[str, Any]
    ledger_assignments: dict[str, str] = Field(default_factory=dict)
    new_ledgers: list[QuickCreateLedger] = Field(default_factory=list)
    actor: str = "ca_reviewer"


class SyncRequestBody(BaseModel):
    target: Literal["tally", "zoho"] = "tally"
    company_name: Optional[str] = None


class LedgerImportJsonBody(BaseModel):
    format: Literal["csv", "xml"] = "csv"
    content: str


def parse_tally_ledger_csv(content: str) -> list[dict[str, Optional[str]]]:
    """Parse CSV ledger master supporting common Tally/Zoho headers."""
    reader = csv.DictReader(io.StringIO(content.strip()))
    if not reader.fieldnames:
        return []

    parsed: list[dict[str, Optional[str]]] = []
    for row in reader:
        lower_row = {str(k).strip().lower(): (v.strip() if v else "") for k, v in row.items() if k}
        name = (
            lower_row.get("ledger_name")
            or lower_row.get("ledger name")
            or lower_row.get("name")
            or lower_row.get("party name")
            or ""
        )
        group = (
            lower_row.get("ledger_group")
            or lower_row.get("ledger group")
            or lower_row.get("group")
            or lower_row.get("parent")
            or "Sundry Creditors"
        )
        gstin = (
            lower_row.get("gstin")
            or lower_row.get("gstin/uin")
            or lower_row.get("gst no")
            or ""
        ).upper() or None
        if name:
            parsed.append({"ledger_name": name, "ledger_group": group, "gstin": gstin})
    return parsed


def parse_tally_ledger_xml(content: str) -> list[dict[str, Optional[str]]]:
    """Parse TallyPrime Master XML (<LEDGER NAME='...'><PARENT>...</PARENT>...</LEDGER>)."""
    root = ET.fromstring(content)
    parsed: list[dict[str, Optional[str]]] = []
    seen: set[str] = set()

    for ledger_el in root.iter("LEDGER"):
        name = (ledger_el.attrib.get("NAME") or "").strip()
        if not name:
            name_node = ledger_el.find(".//NAME")
            if name_node is not None and name_node.text:
                name = name_node.text.strip()
        if not name or name in seen:
            continue
        seen.add(name)

        parent_el = ledger_el.find("PARENT")
        group = (
            parent_el.text.strip()
            if parent_el is not None and parent_el.text
            else "Sundry Creditors"
        )

        gstin: Optional[str] = None
        for tag in ("PARTYGSTIN", "GSTIN", "VATTINNUMBER"):
            g_el = ledger_el.find(f".//{tag}")
            if g_el is not None and g_el.text and g_el.text.strip():
                gstin = g_el.text.strip().upper()
                break

        parsed.append({"ledger_name": name, "ledger_group": group, "gstin": gstin})

    return parsed


@router.get("/dashboard/summary")
async def get_dashboard_summary(
    client_id: Optional[uuid.UUID] = Query(default=None),
    filing_period: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    all_clients = (
        await db.execute(select(Client).where(Client.is_active.is_(True)).order_by(Client.name.asc()))
    ).scalars().all()
    client_map = {c.id: c for c in all_clients}

    req_stmt = select(DocumentRequest).order_by(
        DocumentRequest.internal_due_date.asc(), DocumentRequest.created_at.desc()
    )
    if client_id is not None:
        req_stmt = req_stmt.where(DocumentRequest.client_id == client_id)
    if filing_period:
        req_stmt = req_stmt.where(DocumentRequest.filing_period == filing_period)

    requests = (await db.execute(req_stmt)).scalars().all()

    # Check which requests have is_new_vendor transactions or WhatsApp/Email provenance
    req_ids = [r.id for r in requests]
    parent_ids = [r.parent_request_id for r in requests if r.parent_request_id is not None]
    lookup_ids = list({*req_ids, *parent_ids})
    new_vendor_req_ids: set[uuid.UUID] = set()
    channel_by_req_id: dict[uuid.UUID, tuple[str, Optional[str]]] = {}
    if req_ids:
        nv_rows = (
            await db.execute(
                select(ExtractedTransaction.request_id).where(
                    ExtractedTransaction.request_id.in_(req_ids),
                    ExtractedTransaction.is_new_vendor.is_(True),
                )
            )
        ).all()
        new_vendor_req_ids = {row[0] for row in nv_rows}

    if lookup_ids:
        audit_rows = (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.request_id.in_(lookup_ids),
                    AuditLog.action.in_(["WEBHOOK_WHATSAPP_INGESTED", "WEBHOOK_EMAIL_INGESTED"]),
                )
            )
        ).scalars().all()
        for al in audit_rows:
            if al.request_id:
                ch = "whatsapp" if al.action == "WEBHOOK_WHATSAPP_INGESTED" else "email"
                msg_id = (al.details or {}).get("provider_message_id")
                channel_by_req_id[al.request_id] = (ch, msg_id)

    statuses = [
        RequestStatus.PENDING.value,
        RequestStatus.RECEIVED.value,
        RequestStatus.VERIFIED.value,
        RequestStatus.NEEDS_REVIEW.value,
        RequestStatus.ESCALATED.value,
        RequestStatus.SYNCED.value,
    ]
    totals = {s: 0 for s in statuses}
    per_client_counts: dict[uuid.UUID, dict[str, int]] = {
        c.id: {s: 0 for s in statuses} for c in all_clients
    }

    distinct_periods = sorted(
        {
            r[0]
            for r in (await db.execute(select(DocumentRequest.filing_period).distinct())).all()
            if r[0]
        },
        reverse=True,
    )

    request_rows: list[dict[str, Any]] = []
    for req in requests:
        st = req.status
        if st in totals:
            totals[st] += 1
        if req.client_id in per_client_counts and st in per_client_counts[req.client_id]:
            per_client_counts[req.client_id][st] += 1

        c_obj = client_map.get(req.client_id)
        ch_info = channel_by_req_id.get(req.id) or (
            channel_by_req_id.get(req.parent_request_id)
            if req.parent_request_id
            else None
        )
        source_channel = ch_info[0] if ch_info else "manual"
        provider_msg_id = ch_info[1] if ch_info else None
        request_rows.append(
            {
                "id": str(req.id),
                "client_id": str(req.client_id),
                "client_name": c_obj.name if c_obj else "Unknown",
                "parent_request_id": str(req.parent_request_id) if req.parent_request_id else None,
                "filing_period": req.filing_period,
                "doc_type": req.doc_type,
                "internal_due_date": req.internal_due_date.isoformat(),
                "status": req.status,
                "reminder_count": req.reminder_count,
                "error_codes": req.error_codes or [],
                "archived_file_url": req.archived_file_url,
                "has_new_vendor": req.id in new_vendor_req_ids,
                "source_channel": source_channel,
                "provider_message_id": provider_msg_id,
                "updated_at": req.updated_at.isoformat() if req.updated_at else None,
            }
        )

    total_count = len(requests)
    completed_count = totals[RequestStatus.VERIFIED.value] + totals[RequestStatus.SYNCED.value]
    completion_percent = round((completed_count / total_count) * 100) if total_count > 0 else 0

    client_summaries: list[dict[str, Any]] = []
    for c in all_clients:
        c_counts = per_client_counts[c.id]
        c_total = sum(c_counts.values())
        c_done = c_counts[RequestStatus.VERIFIED.value] + c_counts[RequestStatus.SYNCED.value]
        c_pct = round((c_done / c_total) * 100) if c_total > 0 else 0
        client_summaries.append(
            {
                "id": str(c.id),
                "name": c.name,
                "gstin": c.gstin,
                "pan": c.pan,
                "tier": c.tier,
                "total_requests": c_total,
                "counts_by_status": c_counts,
                "progress_percent": c_pct,
            }
        )

    return {
        "clients": client_summaries,
        "filing_periods": distinct_periods,
        "totals": {
            **totals,
            "total": total_count,
            "completion_percent": completion_percent,
        },
        "requests": request_rows,
    }


@router.get("/requests/{request_id}")
async def get_request_detail(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    doc_req = await db.get(DocumentRequest, request_id)
    if doc_req is None:
        raise HTTPException(status_code=404, detail="DocumentRequest not found")

    client = await db.get(Client, doc_req.client_id)
    txns = (
        await db.execute(
            select(ExtractedTransaction).where(ExtractedTransaction.request_id == request_id)
        )
    ).scalars().all()
    ledgers = (
        await db.execute(
            select(ClientLedger)
            .where(ClientLedger.client_id == doc_req.client_id)
            .order_by(ClientLedger.ledger_name.asc())
        )
    ).scalars().all()

    return {
        "request": {
            "id": str(doc_req.id),
            "client_id": str(doc_req.client_id),
            "client_name": client.name if client else "Unknown",
            "client_gstin": client.gstin if client else None,
            "client_tier": client.tier if client else "SMB",
            "filing_period": doc_req.filing_period,
            "doc_type": doc_req.doc_type,
            "internal_due_date": doc_req.internal_due_date.isoformat(),
            "status": doc_req.status,
            "reminder_count": doc_req.reminder_count,
            "raw_file_uri": doc_req.raw_file_uri,
            "unlocked_file_uri": doc_req.unlocked_file_uri,
            "archived_file_url": doc_req.archived_file_url,
            "canonical_payload": doc_req.canonical_payload or {},
        },
        "error_codes": doc_req.error_codes or [],
        "extracted_transactions": [
            {
                "id": str(t.id),
                "txn_hash": t.txn_hash,
                "canonical_json": t.canonical_json,
                "mapped_ledger_id": str(t.mapped_ledger_id) if t.mapped_ledger_id else None,
                "is_new_vendor": t.is_new_vendor,
            }
            for t in txns
        ],
        "pdf_preview_url": f"/api/requests/{request_id}/pdf",
        "client_ledgers": [
            {
                "id": str(l.id),
                "ledger_name": l.ledger_name,
                "ledger_group": l.ledger_group,
                "gstin": l.gstin,
            }
            for l in ledgers
        ],
    }


@router.get("/requests/{request_id}/pdf")
async def stream_request_pdf(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    storage: StorageBackend = Depends(get_dashboard_storage),
) -> Response:
    doc_req = await db.get(DocumentRequest, request_id)
    if doc_req is None:
        raise HTTPException(status_code=404, detail="DocumentRequest not found")

    uri = doc_req.unlocked_file_uri or doc_req.raw_file_uri
    if not uri:
        raise HTTPException(status_code=404, detail="No PDF file attached to this request")

    try:
        file_bytes = await storage.get_bytes(uri)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Stored PDF not found") from exc

    media_type = "application/pdf"
    if uri.lower().endswith(".png"):
        media_type = "image/png"
    elif uri.lower().endswith((".jpg", ".jpeg")):
        media_type = "image/jpeg"

    return Response(
        content=file_bytes,
        media_type=media_type,
        headers={"Content-Disposition": f'inline; filename="{request_id}.pdf"'},
    )


@router.post("/requests/{request_id}/revalidate-and-approve")
async def revalidate_and_approve_request(
    request_id: uuid.UUID,
    body: RevalidateApproveBody,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    doc_req = await db.get(DocumentRequest, request_id)
    if doc_req is None:
        raise HTTPException(status_code=404, detail="DocumentRequest not found")
    client = await db.get(Client, doc_req.client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")

    assignments = dict(body.ledger_assignments)

    # 1. Quick-create any inline new ledgers
    for nl in body.new_ledgers:
        existing_l = (
            await db.execute(
                select(ClientLedger).where(
                    ClientLedger.client_id == client.id,
                    ClientLedger.ledger_name == nl.ledger_name.strip(),
                )
            )
        ).scalar_one_or_none()
        if existing_l is None:
            existing_l = ClientLedger(
                client_id=client.id,
                ledger_name=nl.ledger_name.strip(),
                ledger_group=nl.ledger_group.strip(),
                gstin=nl.gstin.strip().upper() if nl.gstin else None,
            )
            db.add(existing_l)
            await db.flush()
        target_key = nl.assign_to_txn_id or "default"
        assignments[target_key] = str(existing_l.id)

    # 2. Gather existing txn hashes from OTHER requests for duplicate guardrail
    existing_hash_rows = (
        await db.execute(
            select(ExtractedTransaction.txn_hash)
            .join(DocumentRequest, ExtractedTransaction.request_id == DocumentRequest.id)
            .where(
                DocumentRequest.client_id == client.id,
                DocumentRequest.id != doc_req.id,
            )
        )
    ).all()
    existing_hashes = {r[0] for r in existing_hash_rows}

    # 3. Re-run 5-layer deterministic Decimal validator
    canonical_data = dict(body.canonical_payload)
    validation = validate_document_math(
        canonical_data,
        doc_type=doc_req.doc_type,
        filing_period=doc_req.filing_period,
        client_profile={
            "id": str(client.id),
            "name": client.name,
            "gstin": client.gstin,
            "tier": client.tier,
        },
        existing_txn_hashes=existing_hashes,
    )

    if not validation.is_valid:
        err_dicts = [e.model_dump() for e in validation.errors]
        doc_req.error_codes = err_dicts
        doc_req.canonical_payload = to_json_safe(canonical_data)
        await db.commit()
        raise HTTPException(
            status_code=422,
            detail={
                "approved": False,
                "message": "Deterministic math/GST validation failed.",
                "errors": err_dicts,
            },
        )

    # 4. Run ledger mapping & apply explicit CA assignments
    old_txns = (
        await db.execute(
            select(ExtractedTransaction).where(ExtractedTransaction.request_id == doc_req.id)
        )
    ).scalars().all()
    old_txn_ids = [str(t.id) for t in old_txns]

    ledgers = (
        await db.execute(
            select(ClientLedger).where(ClientLedger.client_id == client.id)
        )
    ).scalars().all()
    ledger_by_id = {str(l.id): l for l in ledgers}

    mapped_state = await map_ledgers_node(
        {
            "request_id": str(doc_req.id),
            "client_id": str(client.id),
            "doc_type": doc_req.doc_type,
            "canonical_data": canonical_data,
        },
        db_session=db,
    )
    new_txns = list(mapped_state.get("extracted_transactions") or [])
    updated_canonical = dict(mapped_state.get("canonical_data") or canonical_data)
    unresolved_new_vendor = bool(mapped_state.get("has_unresolved_new_vendor", False))

    for idx, txn in enumerate(new_txns):
        assigned_id: Optional[str] = None
        if idx < len(old_txn_ids) and old_txn_ids[idx] in assignments:
            assigned_id = assignments[old_txn_ids[idx]]
        elif f"row_{idx}" in assignments:
            assigned_id = assignments[f"row_{idx}"]
        elif "default" in assignments:
            assigned_id = assignments["default"]

        if assigned_id and assigned_id in ledger_by_id:
            chosen = ledger_by_id[assigned_id]
            txn["mapped_ledger_id"] = str(chosen.id)
            txn["is_new_vendor"] = False
            txn["canonical_json"]["mapped_ledger_name"] = chosen.ledger_name
            if doc_req.doc_type != DocType.BANK_STATEMENT.value:
                updated_canonical["mapped_ledger_name"] = chosen.ledger_name

    # Recompute unresolved new vendor blocker after assignments
    if doc_req.doc_type != DocType.BANK_STATEMENT.value:
        unresolved_new_vendor = any(bool(t.get("is_new_vendor")) for t in new_txns)

    if unresolved_new_vendor:
        suspense_err = [
            {
                "code": ErrorCode.ERR_NEW_VENDOR_SUSPENSE.value,
                "row_index": None,
                "message": "Vendor ledger is still unmapped (Suspense / New Vendor). Assign a ledger before approving.",
            }
        ]
        doc_req.error_codes = suspense_err
        doc_req.canonical_payload = to_json_safe(updated_canonical)
        await db.commit()
        raise HTTPException(
            status_code=422,
            detail={
                "approved": False,
                "message": "Unresolved new vendor ledger assignment required.",
                "errors": suspense_err,
            },
        )

    # 5. Persist VERIFIED state, replace ExtractedTransaction rows, promote AUTO_LEARNED aliases
    doc_req.status = RequestStatus.VERIFIED.value
    doc_req.error_codes = []
    doc_req.canonical_payload = to_json_safe(updated_canonical)

    await db.execute(
        delete(ExtractedTransaction).where(ExtractedTransaction.request_id == doc_req.id)
    )
    for txn in new_txns:
        m_id = uuid.UUID(str(txn["mapped_ledger_id"])) if txn.get("mapped_ledger_id") else None
        db.add(
            ExtractedTransaction(
                request_id=doc_req.id,
                txn_hash=str(txn.get("txn_hash") or ""),
                canonical_json=to_json_safe(txn.get("canonical_json") or {}),
                mapped_ledger_id=m_id,
                is_new_vendor=bool(txn.get("is_new_vendor", False)),
            )
        )

    promoted_aliases = await promote_column_aliases_verified(db, doc_req.doc_type)

    db.add(
        AuditLog(
            request_id=doc_req.id,
            action="CA_REVALIDATED_AND_APPROVED",
            actor=body.actor,
            details={
                "promoted_aliases": promoted_aliases,
                "transaction_count": len(new_txns),
            },
        )
    )
    await db.commit()

    return {
        "approved": True,
        "request_id": str(doc_req.id),
        "status": RequestStatus.VERIFIED.value,
        "promoted_aliases": promoted_aliases,
        "errors": [],
    }


@router.post("/requests/{request_id}/sync")
async def sync_verified_request(
    request_id: uuid.UUID,
    body: SyncRequestBody,
    db: AsyncSession = Depends(get_db),
    storage: StorageBackend = Depends(get_dashboard_storage),
    archive_adapter: ArchiveStorageAdapter = Depends(get_archive_adapter),
    zoho_adapter: ZohoBooksAdapter = Depends(get_zoho_adapter),
) -> dict[str, Any]:
    doc_req = await db.get(DocumentRequest, request_id)
    if doc_req is None:
        raise HTTPException(status_code=404, detail="DocumentRequest not found")
    if doc_req.status not in {RequestStatus.VERIFIED.value, RequestStatus.SYNCED.value}:
        raise HTTPException(
            status_code=422,
            detail=f"Only VERIFIED requests can be synced (current status: {doc_req.status})",
        )

    client = await db.get(Client, doc_req.client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")

    txns = (
        await db.execute(
            select(ExtractedTransaction).where(ExtractedTransaction.request_id == doc_req.id)
        )
    ).scalars().all()
    ledgers = (
        await db.execute(
            select(ClientLedger).where(ClientLedger.client_id == client.id)
        )
    ).scalars().all()

    txn_dicts = [
        {
            "id": str(t.id),
            "txn_hash": t.txn_hash,
            "canonical_json": t.canonical_json,
            "mapped_ledger_id": str(t.mapped_ledger_id) if t.mapped_ledger_id else None,
            "is_new_vendor": t.is_new_vendor,
        }
        for t in txns
    ]
    ledger_dicts = [
        {
            "id": str(l.id),
            "ledger_name": l.ledger_name,
            "ledger_group": l.ledger_group,
            "gstin": l.gstin,
        }
        for l in ledgers
    ]

    # Archive & rename PDF to YYYY-MM_ClientName_DocType.pdf
    source_uri = doc_req.unlocked_file_uri or doc_req.raw_file_uri
    if source_uri:
        file_bytes = await storage.get_bytes(source_uri)
        ext = source_uri.rsplit(".", 1)[-1] if "." in source_uri else "pdf"
        mime = "application/pdf" if ext.lower() == "pdf" else f"image/{ext.lower()}"
        archived_url = await archive_adapter.archive_document(
            file_bytes=file_bytes,
            filing_period=doc_req.filing_period,
            client_name=client.name,
            doc_type=doc_req.doc_type,
            mime_type=mime,
            ext=ext,
        )
    else:
        archived_url = doc_req.archived_file_url or "archived://no-source-pdf"

    doc_req.archived_file_url = archived_url

    if body.target == "tally":
        exporter = TallyPrimeXMLExporter()
        try:
            xml_content = exporter.generate_vouchers_xml(
                company_name=body.company_name or client.name,
                doc_type=doc_req.doc_type,
                transactions=txn_dicts,
                client_ledgers=ledger_dicts,
                archived_file_url=archived_url,
                canonical_payload=doc_req.canonical_payload,
            )
        except TallyExportValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        doc_req.status = RequestStatus.SYNCED.value
        db.add(
            AuditLog(
                request_id=doc_req.id,
                action="SYNCED_TALLY_DRAFT_XML",
                actor="dashboard_sync",
                details={"archived_file_url": archived_url, "vouchers": len(txn_dicts)},
            )
        )
        await db.commit()
        safe_client = sanitize_client_name(client.name)
        return {
            "status": RequestStatus.SYNCED.value,
            "target": "tally",
            "archived_file_url": archived_url,
            "filename": f"{doc_req.filing_period}_{safe_client}_TallyDraft.xml",
            "xml_content": xml_content,
        }

    # Zoho Books Draft Sync
    zoho_resp = await zoho_adapter.push_draft_record(
        doc_type=doc_req.doc_type,
        transactions=txn_dicts,
        archived_file_url=archived_url,
        canonical_payload=doc_req.canonical_payload,
    )
    doc_req.status = RequestStatus.SYNCED.value
    db.add(
        AuditLog(
            request_id=doc_req.id,
            action="SYNCED_ZOHO_DRAFT",
            actor="dashboard_sync",
            details={"archived_file_url": archived_url, "records": len(txn_dicts)},
        )
    )
    await db.commit()
    return {
        "status": RequestStatus.SYNCED.value,
        "target": "zoho",
        "archived_file_url": archived_url,
        "zoho_response": zoho_resp,
    }


@router.get("/clients/{client_id}/ledgers")
async def list_client_ledgers(
    client_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    client = await db.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")

    ledgers = (
        await db.execute(
            select(ClientLedger)
            .where(ClientLedger.client_id == client_id)
            .order_by(ClientLedger.ledger_name.asc())
        )
    ).scalars().all()

    return {
        "client_id": str(client_id),
        "ledgers": [
            {
                "id": str(l.id),
                "ledger_name": l.ledger_name,
                "ledger_group": l.ledger_group,
                "gstin": l.gstin,
            }
            for l in ledgers
        ],
    }


@router.post("/clients/{client_id}/ledgers/import")
async def import_client_ledgers(
    client_id: uuid.UUID,
    request: Request,
    file: Optional[UploadFile] = File(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    client = await db.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")

    raw_text = ""
    fmt = "csv"
    if file is not None:
        raw_bytes = await file.read()
        raw_text = raw_bytes.decode("utf-8-sig")
        fname = (file.filename or "").lower()
        if fname.endswith(".xml") or raw_text.lstrip().startswith("<"):
            fmt = "xml"
    else:
        content_type = (request.headers.get("content-type") or "").lower()
        if "application/json" in content_type:
            body_json = await request.json()
            parsed_body = LedgerImportJsonBody.model_validate(body_json)
            raw_text = parsed_body.content
            fmt = parsed_body.format
        else:
            raw_text = (await request.body()).decode("utf-8-sig")
            if raw_text.lstrip().startswith("<"):
                fmt = "xml"

    if fmt == "xml":
        try:
            entries = parse_tally_ledger_xml(raw_text)
        except ET.ParseError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid Tally Master XML: {exc}") from exc
    else:
        entries = parse_tally_ledger_csv(raw_text)

    if not entries:
        raise HTTPException(status_code=400, detail="No valid ledgers found in uploaded CSV/XML")

    existing_rows = (
        await db.execute(select(ClientLedger).where(ClientLedger.client_id == client_id))
    ).scalars().all()
    existing_by_name = {l.ledger_name.strip(): l for l in existing_rows}

    imported_count = 0
    updated_count = 0
    for item in entries:
        name = str(item["ledger_name"]).strip()
        group = str(item["ledger_group"] or "Sundry Creditors").strip()
        gstin = item.get("gstin")
        if name in existing_by_name:
            rec = existing_by_name[name]
            rec.ledger_group = group
            rec.gstin = gstin
            updated_count += 1
        else:
            new_rec = ClientLedger(
                client_id=client_id,
                ledger_name=name,
                ledger_group=group,
                gstin=gstin,
            )
            db.add(new_rec)
            existing_by_name[name] = new_rec
            imported_count += 1

    db.add(
        AuditLog(
            request_id=None,
            action="IMPORTED_CLIENT_LEDGERS",
            actor="dashboard_importer",
            details={
                "client_id": str(client_id),
                "format": fmt,
                "imported_count": imported_count,
                "updated_count": updated_count,
            },
        )
    )
    await db.commit()

    all_ledgers = (
        await db.execute(
            select(ClientLedger)
            .where(ClientLedger.client_id == client_id)
            .order_by(ClientLedger.ledger_name.asc())
        )
    ).scalars().all()

    return {
        "client_id": str(client_id),
        "imported_count": imported_count,
        "updated_count": updated_count,
        "ledgers": [
            {
                "id": str(l.id),
                "ledger_name": l.ledger_name,
                "ledger_group": l.ledger_group,
                "gstin": l.gstin,
            }
            for l in all_ledgers
        ],
    }


SAMPLE_DESCRIPTIONS: dict[str, dict[str, str]] = {
    "01_hdfc_bank_statement_LOCKED_AAACM4412R.pdf": {
        "title": "Encrypted HDFC Bank Statement (PAN-Locked)",
        "highlight": "AES-256 locked with AAACM4412R -> Node 1 auto-unlocks via PAN rule & verifies all 3 rows",
    },
    "02_apex_steel_gst_invoice_VALID.pdf": {
        "title": "Valid Intra-State GST Purchase Invoice",
        "highlight": "Apex Steel Suppliers -> matches Client Ledger + CGST/SGST -> VERIFIED",
    },
    "03_sharma_sons_gst_error_AND_new_vendor.pdf": {
        "title": "GST State-Code Error + Unseen Vendor Invoice",
        "highlight": "Charges IGST on 27->27 intra-state + new vendor -> routed to NEEDS_REVIEW",
    },
    "04_bundled_two_tax_invoices.pdf": {
        "title": "Bundled 2-Bill Multi-Invoice PDF",
        "highlight": "Node 3 splits 2 pages into 2 child requests (1 VERIFIED + 1 New Vendor NEEDS_REVIEW)",
    },
    "05_blurry_receipt_scan.png": {
        "title": "Blurry Receipt Photo",
        "highlight": "Node 2 Laplacian blur check rejects scan immediately with ERR_UNREADABLE_SCAN",
    },
}


@router.get("/demo/samples")
async def list_demo_samples() -> dict[str, Any]:
    if not SAMPLES_DIR.exists():
        return {"samples": []}
    items: list[dict[str, Any]] = []
    for f in sorted(SAMPLES_DIR.iterdir()):
        if not f.is_file():
            continue
        meta = SAMPLE_DESCRIPTIONS.get(f.name, {})
        items.append(
            {
                "filename": f.name,
                "size_bytes": f.stat().st_size,
                "title": meta.get("title", f.name),
                "highlight": meta.get("highlight", "Sample document"),
                "download_url": f"/api/demo/samples/{f.name}",
            }
        )
    return {"samples": items}


@router.get("/demo/samples/{filename}")
async def download_demo_sample(filename: str) -> Response:
    if not SAMPLES_DIR.exists():
        raise HTTPException(status_code=404, detail="Demo samples directory not found")
    target = (SAMPLES_DIR / filename).resolve()
    if not str(target).startswith(str(SAMPLES_DIR.resolve())) or not target.is_file():
        raise HTTPException(status_code=404, detail="Sample file not found")
    ext = target.suffix.lower()
    media_type = "image/png" if ext == ".png" else "application/pdf"
    return Response(
        content=target.read_bytes(),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{target.name}"'},
    )


@router.post("/demo/whatsapp-upload")
async def simulate_whatsapp_upload(
    client_id: uuid.UUID = Form(...),
    filing_period: str = Form("2026-04"),
    sample_filename: Optional[str] = Form(default=None),
    file: Optional[UploadFile] = File(default=None),
    db: AsyncSession = Depends(get_db),
    storage: StorageBackend = Depends(get_dashboard_storage),
) -> dict[str, Any]:
    client = await db.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")

    if file is not None:
        raw_bytes = await file.read()
        filename = file.filename or "whatsapp_upload.pdf"
        mime_type = file.content_type or (
            "image/png" if filename.lower().endswith(".png") else "application/pdf"
        )
    elif sample_filename:
        target = (SAMPLES_DIR / sample_filename).resolve()
        if not str(target).startswith(str(SAMPLES_DIR.resolve())) or not target.is_file():
            raise HTTPException(status_code=404, detail="Sample file not found")
        raw_bytes = target.read_bytes()
        filename = target.name
        mime_type = "image/png" if filename.lower().endswith(".png") else "application/pdf"
    else:
        raise HTTPException(status_code=400, detail="Provide either a file upload or sample_filename")

    sender_phone = client.whatsapp_number or "+919820011223"
    if not client.whatsapp_number:
        client.whatsapp_number = sender_phone
        await db.flush()

    wamid = f"wamid.wa_{uuid.uuid4().hex[:14]}"
    media_kind = "image" if mime_type.startswith("image/") else "document"
    encoded_b64 = base64.b64encode(raw_bytes).decode("ascii")

    meta_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "id": wamid,
                                    "from": sender_phone.lstrip("+").replace(" ", ""),
                                    "filing_period": filing_period,
                                    "type": media_kind,
                                    media_kind: {
                                        "id": f"media_{uuid.uuid4().hex[:8]}",
                                        "mime_type": mime_type,
                                        "filename": filename,
                                        "content_base64": encoded_b64,
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        ],
    }

    ingest_res = await process_whatsapp_payload(
        payload=meta_payload,
        db=db,
        storage=storage,
        debouncer=_DEMO_DEBOUNCER,
        downloader=None,
        run_in_process=True,
    )

    # Return a clean redacted webhook preview (without dumping huge base64 string)
    preview_payload = json.loads(json.dumps(meta_payload))
    preview_media = preview_payload["entry"][0]["changes"][0]["value"]["messages"][0][media_kind]
    preview_media["content_base64"] = f"<{len(raw_bytes)} bytes base64>"

    return {
        "provider_message_id": wamid,
        "from_phone": sender_phone,
        "filename": filename,
        "webhook_payload": preview_payload,
        **ingest_res,
    }
