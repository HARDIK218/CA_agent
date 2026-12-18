from __future__ import annotations

import base64
from datetime import date, datetime, timezone
import mimetypes
import re
from typing import Any, Callable, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.adapters.storage import StorageBackend
from backend.app.config import get_settings
from backend.app.db.models import AuditLog, Client, DocumentRequest, WebhookEvent
from backend.app.db.schemas import DocType, RequestStatus
from backend.app.graph.workflow import build_document_workflow
from backend.app.services.debounce import BurstDebouncer, format_combined_burst_reply


def current_filing_period() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return digits[-10:] if len(digits) >= 10 else digits


def infer_extension(filename: Optional[str], mime_type: Optional[str]) -> str:
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[-1].lower().strip()
        if ext:
            return ext
    if mime_type:
        guessed = mimetypes.guess_extension(mime_type.split(";")[0].strip())
        if guessed:
            return guessed.lstrip(".")
    return "pdf"


def extract_whatsapp_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Support both Meta Cloud API nested `entry.changes.value.messages` and flat test payloads."""
    if "messages" in payload and isinstance(payload["messages"], list):
        return payload["messages"]
    if "provider_message_id" in payload or "id" in payload:
        return [payload]
    messages: list[dict[str, Any]] = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            messages.extend(value.get("messages") or [])
    return messages


def extract_whatsapp_media_specs(msg: dict[str, Any]) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    msg_type = msg.get("type")
    if msg_type in {"document", "image"} and isinstance(msg.get(msg_type), dict):
        specs.append(msg[msg_type])
    elif isinstance(msg.get("document"), dict):
        specs.append(msg["document"])
    elif isinstance(msg.get("image"), dict):
        specs.append(msg["image"])
    elif isinstance(msg.get("media"), list):
        specs.extend(m for m in msg["media"] if isinstance(m, dict))
    return specs


async def find_client_by_whatsapp(
    db: AsyncSession, sender_phone: str
) -> Optional[Client]:
    target = normalize_phone(sender_phone)
    if not target:
        return None
    clients = (await db.execute(select(Client))).scalars().all()
    for client in clients:
        if client.whatsapp_number and normalize_phone(client.whatsapp_number) == target:
            return client
    return None


async def register_webhook_event(
    db: AsyncSession, provider_message_id: str, provider: str
) -> bool:
    """Record provider_message_id idempotently. Returns False if already processed."""
    existing = await db.get(WebhookEvent, provider_message_id)
    if existing is not None:
        return False
    db.add(WebhookEvent(provider_message_id=provider_message_id, provider=provider))
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        return False
    return True


async def assign_or_create_document_request(
    db: AsyncSession,
    *,
    client: Client,
    filing_period: str,
    s3_uri: str,
) -> DocumentRequest:
    stmt = (
        select(DocumentRequest)
        .where(
            DocumentRequest.client_id == client.id,
            DocumentRequest.filing_period == filing_period,
            DocumentRequest.status == RequestStatus.PENDING.value,
            DocumentRequest.raw_file_uri.is_(None),
        )
        .order_by(DocumentRequest.internal_due_date.asc())
    )
    existing_req = (await db.execute(stmt)).scalars().first()
    if existing_req is not None:
        existing_req.raw_file_uri = s3_uri
        await db.flush()
        return existing_req

    new_req = DocumentRequest(
        client_id=client.id,
        filing_period=filing_period,
        doc_type=DocType.UNKNOWN.value,
        internal_due_date=date.today(),
        status=RequestStatus.RECEIVED.value,
        raw_file_uri=s3_uri,
        error_codes=[],
    )
    db.add(new_req)
    await db.flush()
    return new_req


def _format_bot_reply(result: dict[str, Any], filename: str) -> str:
    if result.get("client_reply_message"):
        return str(result["client_reply_message"])
    children = result.get("child_requests") or []
    if children:
        verified_n = sum(1 for c in children if c.get("status") == "VERIFIED")
        review_n = len(children) - verified_n
        return (
            f"Split bundled PDF ({filename}) into {len(children)} invoices: "
            f"{verified_n} VERIFIED, {review_n} NEEDS_REVIEW."
        )
    status = result.get("status", "RECEIVED")
    doc_type = result.get("doc_type", "DOCUMENT")
    if status == RequestStatus.VERIFIED.value:
        return (
            f"Received {filename} via WhatsApp! Classified as {doc_type}, "
            "passed all 5 math & GST checks, and marked VERIFIED."
        )
    if result.get("has_unresolved_new_vendor"):
        return (
            f"Received {filename} via WhatsApp ({doc_type}). Math passed, "
            "routed to NEEDS_REVIEW for New Vendor ledger mapping."
        )
    err_codes = [e.get("code") for e in (result.get("errors") or [])]
    return (
        f"Received {filename} via WhatsApp ({doc_type}). "
        f"Flagged for CA review ({', '.join(err_codes) or 'NEEDS_REVIEW'})."
    )


async def process_whatsapp_payload(
    *,
    payload: dict[str, Any],
    db: AsyncSession,
    storage: StorageBackend,
    debouncer: BurstDebouncer,
    downloader: Any,
    pipeline_dispatcher: Optional[Callable[[dict[str, Any]], Any]] = None,
    debounce_scheduler: Optional[Callable[[str, int], Any]] = None,
    run_in_process: bool = False,
) -> dict[str, Any]:
    """Process Meta WhatsApp Cloud API payload with idempotency, storage dump, and optional in-process LangGraph run."""
    settings = get_settings()
    messages = extract_whatsapp_messages(payload)
    if not messages:
        return {"status": "ignored_no_messages", "dispatched": [], "pipeline_results": []}

    dispatched_items: list[dict[str, Any]] = []
    duplicate_ids: list[str] = []
    pipeline_results: list[dict[str, Any]] = []

    for msg in messages:
        provider_msg_id = str(msg.get("id") or msg.get("provider_message_id") or "").strip()
        if not provider_msg_id:
            continue

        is_new = await register_webhook_event(db, provider_msg_id, "whatsapp")
        if not is_new:
            duplicate_ids.append(provider_msg_id)
            continue

        sender_phone = str(msg.get("from") or "")
        client = await find_client_by_whatsapp(db, sender_phone)
        if client is None:
            await db.commit()
            continue

        client.last_inbound_message_at = datetime.now(timezone.utc)
        filing_period = str(msg.get("filing_period") or current_filing_period())
        media_specs = extract_whatsapp_media_specs(msg)

        for media in media_specs:
            if media.get("content_base64"):
                raw_bytes = base64.b64decode(media["content_base64"])
                mime_type = media.get("mime_type") or "application/pdf"
            else:
                raw_bytes, mime_type = await downloader.download_whatsapp_media(
                    media_id=media.get("id"),
                    media_url=media.get("url"),
                )

            filename = media.get("filename") or "document.pdf"
            ext = infer_extension(filename, mime_type)
            s3_key = f"raw/{client.id}/{filing_period}/{uuid.uuid4()}.{ext}"
            s3_uri = await storage.put_bytes(s3_key, raw_bytes, content_type=mime_type)

            doc_req = await assign_or_create_document_request(
                db,
                client=client,
                filing_period=filing_period,
                s3_uri=s3_uri,
            )

            db.add(
                AuditLog(
                    request_id=doc_req.id,
                    action="WEBHOOK_WHATSAPP_INGESTED",
                    actor="webhook_whatsapp",
                    details={
                        "source_channel": "whatsapp",
                        "provider_message_id": provider_msg_id,
                        "client_id": str(client.id),
                        "from": sender_phone,
                        "filename": filename,
                    },
                )
            )
            await db.flush()

            debounce_item = {
                "request_id": str(doc_req.id),
                "s3_uri": s3_uri,
                "filename": filename,
                "provider_message_id": provider_msg_id,
            }
            bucket_count = await debouncer.push(str(client.id), debounce_item)
            if debounce_scheduler is not None:
                debounce_scheduler(str(client.id), settings.debounce_ttl_seconds)

            dispatch_payload = {
                "request_id": str(doc_req.id),
                "client_id": str(client.id),
                "raw_file_uri": s3_uri,
                "filing_period": filing_period,
                "doc_type": doc_req.doc_type,
            }

            if run_in_process:
                workflow = build_document_workflow(db_session=db, storage=storage)
                wf_res = await workflow.ainvoke(
                    {
                        "request_id": str(doc_req.id),
                        "client_id": str(client.id),
                        "client_profile": {
                            "id": str(client.id),
                            "name": client.name,
                            "gstin": client.gstin,
                            "pan": client.pan,
                            "dob_or_incorp_date": (
                                client.dob_or_incorp_date.isoformat()
                                if client.dob_or_incorp_date
                                else None
                            ),
                            "account_last4": client.account_last4,
                            "tier": client.tier,
                            "whatsapp_number": client.whatsapp_number,
                            "email": client.email,
                        },
                        "filing_period": filing_period,
                        "doc_type": doc_req.doc_type,
                        "raw_file_uri": s3_uri,
                    }
                )
                bot_reply = _format_bot_reply(wf_res, filename)
                pipeline_results.append(
                    {
                        "request_id": str(doc_req.id),
                        "filename": filename,
                        "doc_type": wf_res.get("doc_type"),
                        "status": wf_res.get("status"),
                        "is_pdf_unlocked": wf_res.get("is_pdf_unlocked", False),
                        "halt": wf_res.get("halt", False),
                        "halt_reason": wf_res.get("halt_reason"),
                        "errors": wf_res.get("errors", []),
                        "has_unresolved_new_vendor": wf_res.get(
                            "has_unresolved_new_vendor", False
                        ),
                        "child_requests": wf_res.get("child_requests", []),
                        "audit_events": wf_res.get("audit_events", []),
                        "bot_reply": bot_reply,
                    }
                )
            elif pipeline_dispatcher is not None:
                pipeline_dispatcher(dispatch_payload)

            dispatched_items.append(
                {
                    **dispatch_payload,
                    "debounce_count": bucket_count,
                    "provider_message_id": provider_msg_id,
                    "source_channel": "whatsapp",
                }
            )

        await db.commit()

    if duplicate_ids and not dispatched_items:
        return {
            "status": "duplicate_ignored",
            "duplicate_message_ids": duplicate_ids,
            "dispatched": [],
            "pipeline_results": [],
        }

    return {
        "status": "accepted",
        "duplicate_message_ids": duplicate_ids,
        "dispatched": dispatched_items,
        "pipeline_results": pipeline_results,
        "burst_ack": format_combined_burst_reply(
            [{"filename": d.get("raw_file_uri", "").rsplit("/", 1)[-1]} for d in dispatched_items]
        ),
    }
