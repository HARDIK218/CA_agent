from __future__ import annotations

from abc import ABC, abstractmethod
import base64
from datetime import date, datetime, timezone
import hashlib
import hmac
import json
import mimetypes
import re
from typing import Any, Callable, Optional
import uuid

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
import httpx
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.adapters.storage import StorageBackend, get_configured_storage
from backend.app.config import get_settings
from backend.app.db.models import AuditLog, Client, DocumentRequest, WebhookEvent
from backend.app.db.schemas import DocType, HealthResponse, RequestStatus
from backend.app.db.session import get_db
from backend.app.routers.dashboard import get_dashboard_storage, router as dashboard_router
from backend.app.services.debounce import (
    BurstDebouncer,
    RedisBurstDebouncer,
)


class MediaDownloader(ABC):
    """Abstract interface for fetching inbound attachment/media bytes from providers."""

    @abstractmethod
    async def download_whatsapp_media(
        self, media_id: Optional[str] = None, media_url: Optional[str] = None
    ) -> tuple[bytes, str]:
        """Return `(raw_bytes, mime_type)` for a WhatsApp media object."""

    @abstractmethod
    async def download_url(self, url: str) -> bytes:
        """Download raw bytes from an attachment URL."""


class HttpMediaDownloader(MediaDownloader):
    """Production HTTP downloader for Meta WhatsApp Cloud API and Email attachment URLs."""

    async def download_whatsapp_media(
        self, media_id: Optional[str] = None, media_url: Optional[str] = None
    ) -> tuple[bytes, str]:
        settings = get_settings()
        headers = {"Authorization": f"Bearer {settings.whatsapp_access_token}"}
        async with httpx.AsyncClient(timeout=30.0) as client:
            resolved_url = media_url
            mime_type = "application/pdf"
            if media_id and not resolved_url:
                meta_url = (
                    f"https://graph.facebook.com/{settings.whatsapp_api_version}/{media_id}"
                )
                meta_resp = await client.get(meta_url, headers=headers)
                meta_resp.raise_for_status()
                meta_json = meta_resp.json()
                resolved_url = meta_json["url"]
                mime_type = meta_json.get("mime_type") or mime_type
            if not resolved_url:
                raise ValueError("Neither media_id nor media_url provided")
            media_resp = await client.get(resolved_url, headers=headers)
            media_resp.raise_for_status()
            return media_resp.content, media_resp.headers.get("content-type", mime_type)

    async def download_url(self, url: str) -> bytes:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content


class EmailAttachment(BaseModel):
    filename: str = "attachment.pdf"
    content_type: str = "application/pdf"
    content_base64: Optional[str] = None
    url: Optional[str] = None


class InboundEmailWebhook(BaseModel):
    provider_message_id: str
    from_email: str
    subject: Optional[str] = None
    filing_period: Optional[str] = None
    attachments: list[EmailAttachment] = Field(default_factory=list)


def _current_filing_period() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return digits[-10:] if len(digits) >= 10 else digits


def _infer_extension(filename: Optional[str], mime_type: Optional[str]) -> str:
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[-1].lower().strip()
        if ext:
            return ext
    if mime_type:
        guessed = mimetypes.guess_extension(mime_type.split(";")[0].strip())
        if guessed:
            return guessed.lstrip(".")
    return "pdf"


async def _find_client_by_whatsapp(
    db: AsyncSession, sender_phone: str
) -> Optional[Client]:
    target = _normalize_phone(sender_phone)
    if not target:
        return None
    clients = (await db.execute(select(Client))).scalars().all()
    for client in clients:
        if client.whatsapp_number and _normalize_phone(client.whatsapp_number) == target:
            return client
    return None


async def _find_client_by_email(db: AsyncSession, sender_email: str) -> Optional[Client]:
    clean = (sender_email or "").strip().lower()
    if not clean:
        return None
    stmt = select(Client).where(func.lower(Client.email) == clean)
    return (await db.execute(stmt)).scalar_one_or_none()


async def _register_webhook_event(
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


async def _assign_or_create_document_request(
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


def get_storage() -> StorageBackend:
    return get_configured_storage()


def get_debouncer() -> BurstDebouncer:
    return RedisBurstDebouncer()


def get_media_downloader() -> MediaDownloader:
    return HttpMediaDownloader()


def default_pipeline_dispatcher(payload: dict[str, Any]) -> None:
    """Dispatch document processing task to Celery worker."""
    from celery import Celery

    settings = get_settings()
    celery_client = Celery(
        "ca_doc_chase",
        broker=settings.celery_broker_url,
        backend=settings.celery_result_backend,
    )
    celery_client.send_task("process_document_pipeline", kwargs=payload)


def default_debounce_scheduler(client_id: str, ttl_seconds: int) -> None:
    """Schedule the 60-second delayed Celery debounce flush task."""
    from celery import Celery

    settings = get_settings()
    celery_client = Celery(
        "ca_doc_chase",
        broker=settings.celery_broker_url,
        backend=settings.celery_result_backend,
    )
    celery_client.send_task(
        "flush_client_burst_debounce",
        kwargs={"client_id": client_id},
        countdown=ttl_seconds,
    )


def verify_whatsapp_signature(
    raw_body: bytes, signature_header: Optional[str], app_secret: str
) -> bool:
    """Verify Meta Cloud API `X-Hub-Signature-256` HMAC-SHA256 digest."""
    if not app_secret or not signature_header:
        return False
    if not signature_header.startswith("sha256="):
        return False
    provided_sig = signature_header.split("=", 1)[1].strip()
    expected_sig = hmac.new(
        app_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(provided_sig, expected_sig)


def create_app(
    *,
    storage_dep: Optional[Callable[[], StorageBackend]] = None,
    debouncer_dep: Optional[Callable[[], BurstDebouncer]] = None,
    downloader_dep: Optional[Callable[[], MediaDownloader]] = None,
    pipeline_dispatcher: Optional[Callable[[dict[str, Any]], Any]] = None,
    debounce_scheduler: Optional[Callable[[str, int], Any]] = None,
    whatsapp_app_secret: Optional[str] = None,
    app_env: Optional[str] = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="0.4.0",
        debug=settings.debug,
    )

    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins or ["http://localhost:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(dashboard_router)
    if storage_dep is not None:
        app.dependency_overrides[get_dashboard_storage] = storage_dep

    _get_storage = storage_dep or get_storage
    _get_debouncer = debouncer_dep or get_debouncer
    _get_downloader = downloader_dep or get_media_downloader
    _dispatch_pipeline = pipeline_dispatcher or default_pipeline_dispatcher
    _schedule_debounce = debounce_scheduler or default_debounce_scheduler

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    async def healthcheck() -> HealthResponse:
        return HealthResponse(
            status="ok",
            app_name=settings.app_name,
            environment=settings.app_env,
        )

    @app.get("/webhooks/whatsapp", tags=["webhooks"])
    async def verify_whatsapp_webhook(
        hub_mode: str = Query(default="", alias="hub.mode"),
        hub_verify_token: str = Query(default="", alias="hub.verify_token"),
        hub_challenge: str = Query(default="", alias="hub.challenge"),
    ) -> Response:
        if (
            hub_mode == "subscribe"
            and hub_verify_token == get_settings().whatsapp_verify_token
        ):
            return PlainTextResponse(content=hub_challenge, status_code=200)
        raise HTTPException(status_code=403, detail="Invalid WhatsApp verify token")

    @app.post("/webhooks/whatsapp", tags=["webhooks"])
    async def ingest_whatsapp_webhook(
        request: Request,
        db: AsyncSession = Depends(get_db),
        storage: StorageBackend = Depends(_get_storage),
        debouncer: BurstDebouncer = Depends(_get_debouncer),
        downloader: MediaDownloader = Depends(_get_downloader),
    ) -> dict[str, Any]:
        raw_body = await request.body()
        live_settings = get_settings()
        effective_secret = (
            whatsapp_app_secret
            if whatsapp_app_secret is not None
            else live_settings.whatsapp_app_secret
        )
        effective_env = (app_env or live_settings.app_env).lower()
        is_strict = bool(effective_secret) or effective_env not in {"development", "dev", "test"}

        if is_strict:
            sig_header = request.headers.get("X-Hub-Signature-256")
            if not verify_whatsapp_signature(raw_body, sig_header, effective_secret):
                raise HTTPException(
                    status_code=403,
                    detail="Invalid or missing X-Hub-Signature-256",
                )

        payload = json.loads(raw_body.decode("utf-8"))
        messages = _extract_whatsapp_messages(payload)
        if not messages:
            return {"status": "ignored_no_messages", "dispatched": []}

        dispatched_items: list[dict[str, Any]] = []
        duplicate_ids: list[str] = []

        for msg in messages:
            provider_msg_id = str(msg.get("id") or msg.get("provider_message_id") or "").strip()
            if not provider_msg_id:
                continue

            is_new = await _register_webhook_event(db, provider_msg_id, "whatsapp")
            if not is_new:
                duplicate_ids.append(provider_msg_id)
                continue

            sender_phone = str(msg.get("from") or "")
            client = await _find_client_by_whatsapp(db, sender_phone)
            if client is None:
                await db.commit()
                continue

            # Update last_inbound_message_at for 24h Meta Cloud API rule
            client.last_inbound_message_at = datetime.now(timezone.utc)
            filing_period = str(msg.get("filing_period") or _current_filing_period())

            media_specs = _extract_whatsapp_media_specs(msg)
            for media in media_specs:
                if media.get("content_base64"):
                    raw_bytes = base64.b64decode(media["content_base64"])
                    mime_type = media.get("mime_type") or "application/pdf"
                else:
                    raw_bytes, mime_type = await downloader.download_whatsapp_media(
                        media_id=media.get("id"),
                        media_url=media.get("url"),
                    )

                filename = media.get("filename")
                ext = _infer_extension(filename, mime_type)
                s3_key = f"raw/{client.id}/{filing_period}/{uuid.uuid4()}.{ext}"
                s3_uri = await storage.put_bytes(
                    s3_key, raw_bytes, content_type=mime_type
                )

                doc_req = await _assign_or_create_document_request(
                    db,
                    client=client,
                    filing_period=filing_period,
                    s3_uri=s3_uri,
                )

                debounce_item = {
                    "request_id": str(doc_req.id),
                    "s3_uri": s3_uri,
                    "filename": filename or f"{doc_req.id}.{ext}",
                    "provider_message_id": provider_msg_id,
                }
                bucket_count = await debouncer.push(str(client.id), debounce_item)
                _schedule_debounce(str(client.id), settings.debounce_ttl_seconds)

                dispatch_payload = {
                    "request_id": str(doc_req.id),
                    "client_id": str(client.id),
                    "raw_file_uri": s3_uri,
                    "filing_period": filing_period,
                    "doc_type": doc_req.doc_type,
                }
                _dispatch_pipeline(dispatch_payload)
                dispatched_items.append(
                    {
                        **dispatch_payload,
                        "debounce_count": bucket_count,
                    }
                )

            db.add(
                AuditLog(
                    request_id=None,
                    action="WEBHOOK_WHATSAPP_INGESTED",
                    actor="webhook_whatsapp",
                    details={
                        "provider_message_id": provider_msg_id,
                        "client_id": str(client.id),
                        "files": len(media_specs),
                    },
                )
            )
            await db.commit()

        if duplicate_ids and not dispatched_items:
            return {
                "status": "duplicate_ignored",
                "duplicate_message_ids": duplicate_ids,
                "dispatched": [],
            }

        return {
            "status": "accepted",
            "duplicate_message_ids": duplicate_ids,
            "dispatched": dispatched_items,
        }

    @app.post("/webhooks/email", tags=["webhooks"])
    async def ingest_email_webhook(
        payload: InboundEmailWebhook,
        db: AsyncSession = Depends(get_db),
        storage: StorageBackend = Depends(_get_storage),
        debouncer: BurstDebouncer = Depends(_get_debouncer),
        downloader: MediaDownloader = Depends(_get_downloader),
    ) -> dict[str, Any]:
        is_new = await _register_webhook_event(
            db, payload.provider_message_id, "email"
        )
        if not is_new:
            return {
                "status": "duplicate_ignored",
                "provider_message_id": payload.provider_message_id,
                "dispatched": [],
            }

        client = await _find_client_by_email(db, payload.from_email)
        if client is None:
            await db.commit()
            return {"status": "ignored_unknown_sender", "dispatched": []}

        client.last_inbound_message_at = datetime.now(timezone.utc)
        filing_period = payload.filing_period or _current_filing_period()
        dispatched_items: list[dict[str, Any]] = []

        for att in payload.attachments:
            if att.content_base64:
                raw_bytes = base64.b64decode(att.content_base64)
            elif att.url:
                raw_bytes = await downloader.download_url(att.url)
            else:
                continue

            ext = _infer_extension(att.filename, att.content_type)
            s3_key = f"raw/{client.id}/{filing_period}/{uuid.uuid4()}.{ext}"
            s3_uri = await storage.put_bytes(
                s3_key, raw_bytes, content_type=att.content_type
            )
            doc_req = await _assign_or_create_document_request(
                db,
                client=client,
                filing_period=filing_period,
                s3_uri=s3_uri,
            )
            debounce_item = {
                "request_id": str(doc_req.id),
                "s3_uri": s3_uri,
                "filename": att.filename,
                "provider_message_id": payload.provider_message_id,
            }
            bucket_count = await debouncer.push(str(client.id), debounce_item)
            _schedule_debounce(str(client.id), settings.debounce_ttl_seconds)

            dispatch_payload = {
                "request_id": str(doc_req.id),
                "client_id": str(client.id),
                "raw_file_uri": s3_uri,
                "filing_period": filing_period,
                "doc_type": doc_req.doc_type,
            }
            _dispatch_pipeline(dispatch_payload)
            dispatched_items.append({**dispatch_payload, "debounce_count": bucket_count})

        db.add(
            AuditLog(
                request_id=None,
                action="WEBHOOK_EMAIL_INGESTED",
                actor="webhook_email",
                details={
                    "provider_message_id": payload.provider_message_id,
                    "client_id": str(client.id),
                    "files": len(dispatched_items),
                },
            )
        )
        await db.commit()
        return {"status": "accepted", "dispatched": dispatched_items}

    return app


def _extract_whatsapp_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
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


def _extract_whatsapp_media_specs(msg: dict[str, Any]) -> list[dict[str, Any]]:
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


app = create_app()
