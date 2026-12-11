from __future__ import annotations

import hashlib
import io
from typing import Any, Callable, Optional
import uuid

import numpy as np
from PIL import Image
from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.adapters.storage import StorageBackend
from backend.app.db.models import AuditLog, DocumentRequest
from backend.app.db.schemas import ErrorCode, RequestStatus
from backend.app.graph.state import DocumentState


DUPLICATE_FILE_MESSAGE = "We already received this exact file. No further action is needed."
MIN_SCAN_WIDTH = 250
MIN_SCAN_HEIGHT = 250
MIN_BLUR_LAPLACIAN_VAR = 50.0
MIN_BLANK_PIXEL_STD = 2.0
MIN_READABLE_TEXT_CHARS = 15


def _to_uuid(value: str | uuid.UUID | None) -> Optional[uuid.UUID]:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def _check_raster_image_legibility(image: Image.Image) -> tuple[bool, Optional[str]]:
    width, height = image.size
    if width < MIN_SCAN_WIDTH or height < MIN_SCAN_HEIGHT:
        return False, f"Image resolution too low ({width}x{height}px)"

    arr = np.asarray(image.convert("L"), dtype=np.float64)
    if float(np.std(arr)) < MIN_BLANK_PIXEL_STD:
        return False, "Blank image detected"

    lap = (
        -4 * arr[1:-1, 1:-1]
        + arr[:-2, 1:-1]
        + arr[2:, 1:-1]
        + arr[1:-1, :-2]
        + arr[1:-1, 2:]
    )
    lap_var = float(np.var(lap))
    if lap_var < MIN_BLUR_LAPLACIAN_VAR:
        return False, f"Image is too blurry (sharpness score {lap_var:.1f} < {MIN_BLUR_LAPLACIAN_VAR})"

    return True, None


def inspect_document_legibility(file_bytes: bytes) -> tuple[bool, Optional[str], list[str]]:
    """Inspect PDF or image bytes for blank pages, low resolution, blur, or missing text/scans.

    Returns `(is_legible, failure_reason, extracted_page_texts)`.
    """
    if not file_bytes or len(file_bytes) < 16:
        return False, "Uploaded file is empty or corrupted", []

    if file_bytes[:4] == b"%PDF":
        try:
            reader = PdfReader(io.BytesIO(file_bytes))
        except Exception as exc:
            return False, f"Corrupted or unreadable PDF structure ({exc})", []

        if len(reader.pages) == 0:
            return False, "PDF contains zero pages", []

        page_texts: list[str] = []
        embedded_images: list[Image.Image] = []

        for page in reader.pages:
            txt = (page.extract_text() or "").strip()
            page_texts.append(txt)
            try:
                for img_file in getattr(page, "images", []):
                    try:
                        img = Image.open(io.BytesIO(img_file.data))
                        embedded_images.append(img)
                    except Exception:
                        continue
            except Exception:
                pass

        total_chars = sum(len(t) for t in page_texts)
        if total_chars >= MIN_READABLE_TEXT_CHARS:
            return True, None, page_texts

        if not embedded_images:
            return False, "Blank PDF page detected (no readable text layer or embedded scan)", page_texts

        for idx, img in enumerate(embedded_images):
            ok, reason = _check_raster_image_legibility(img)
            if not ok:
                return False, f"Page scan #{idx + 1} failed legibility: {reason}", page_texts

        return True, None, page_texts

    # Raster image upload (JPEG, PNG, TIFF, WEBP)
    try:
        img = Image.open(io.BytesIO(file_bytes))
        img.load()
    except Exception as exc:
        return False, f"Unsupported or corrupted image file ({exc})", []

    ok, reason = _check_raster_image_legibility(img)
    return ok, reason, []


async def preflight_node(
    state: DocumentState,
    *,
    db_session: Optional[AsyncSession] = None,
    storage: Optional[StorageBackend] = None,
    send_client_message: Optional[Callable[[str, str], Any]] = None,
) -> DocumentState:
    """Node 2: Compute SHA-256 on unlocked bytes to block duplicates and check legibility."""
    new_state: DocumentState = dict(state)
    errors = list(new_state.get("errors", []))
    audit_events = list(new_state.get("audit_events", []))

    file_bytes = new_state.get("file_bytes")
    if file_bytes is None:
        uri = new_state.get("unlocked_file_uri") or new_state.get("raw_file_uri") or ""
        if storage is None or not uri:
            raise ValueError("file_bytes or storage + file URI required for preflight")
        file_bytes = await storage.get_bytes(uri)
        new_state["file_bytes"] = file_bytes

    file_sha256 = hashlib.sha256(file_bytes).hexdigest()
    new_state["file_sha256"] = file_sha256

    client_uuid = _to_uuid(new_state.get("client_id"))
    request_uuid = _to_uuid(new_state.get("request_id"))
    filing_period = new_state.get("filing_period", "")

    # 1. Duplicate file check per (client_id, filing_period, file_sha256)
    is_duplicate = False
    if db_session is not None and client_uuid is not None:
        stmt = select(DocumentRequest.id).where(
            DocumentRequest.client_id == client_uuid,
            DocumentRequest.filing_period == filing_period,
            DocumentRequest.file_sha256 == file_sha256,
        )
        if request_uuid is not None:
            stmt = stmt.where(DocumentRequest.id != request_uuid)
        existing_dup = (await db_session.execute(stmt)).first()
        if existing_dup is not None:
            is_duplicate = True

    if is_duplicate:
        err_entry = {
            "code": ErrorCode.ERR_DUPLICATE_FILE.value,
            "row_index": None,
            "message": DUPLICATE_FILE_MESSAGE,
        }
        errors.append(err_entry)
        audit_events.append(
            {
                "action": "PREFLIGHT_DUPLICATE_FILE",
                "actor": "node_preflight",
                "details": {"file_sha256": file_sha256},
            }
        )
        if db_session is not None:
            db_session.add(
                AuditLog(
                    request_id=request_uuid,
                    action="PREFLIGHT_DUPLICATE_FILE",
                    actor="node_preflight",
                    details={"file_sha256": file_sha256},
                )
            )
            await db_session.flush()

        if send_client_message is not None and new_state.get("client_id"):
            maybe_coro = send_client_message(str(new_state["client_id"]), DUPLICATE_FILE_MESSAGE)
            if hasattr(maybe_coro, "__await__"):
                await maybe_coro

        new_state["halt"] = True
        new_state["halt_reason"] = ErrorCode.ERR_DUPLICATE_FILE.value
        new_state["errors"] = errors
        new_state["client_reply_message"] = DUPLICATE_FILE_MESSAGE
        new_state["audit_events"] = audit_events
        return new_state

    # 2. Legibility check
    is_legible, reason, page_texts = inspect_document_legibility(file_bytes)
    if not is_legible:
        rejection_msg = (
            f"The uploaded file could not be processed because it is unreadable ({reason}). "
            "Please reply with a clear, high-resolution copy."
        )
        err_entry = {
            "code": ErrorCode.ERR_UNREADABLE_SCAN.value,
            "row_index": None,
            "message": rejection_msg,
        }
        errors.append(err_entry)
        audit_events.append(
            {
                "action": "PREFLIGHT_UNREADABLE_SCAN",
                "actor": "node_preflight",
                "details": {"reason": reason, "file_sha256": file_sha256},
            }
        )
        if db_session is not None and request_uuid is not None:
            doc_req = await db_session.get(DocumentRequest, request_uuid)
            if doc_req is not None:
                doc_req.status = RequestStatus.PENDING.value
                existing_errors = list(doc_req.error_codes or [])
                existing_errors.append(err_entry)
                doc_req.error_codes = existing_errors
            db_session.add(
                AuditLog(
                    request_id=request_uuid,
                    action="PREFLIGHT_UNREADABLE_SCAN",
                    actor="node_preflight",
                    details=err_entry,
                )
            )
            await db_session.flush()

        if send_client_message is not None and new_state.get("client_id"):
            maybe_coro = send_client_message(str(new_state["client_id"]), rejection_msg)
            if hasattr(maybe_coro, "__await__"):
                await maybe_coro

        new_state["halt"] = True
        new_state["halt_reason"] = ErrorCode.ERR_UNREADABLE_SCAN.value
        new_state["status"] = RequestStatus.PENDING.value
        new_state["errors"] = errors
        new_state["client_reply_message"] = rejection_msg
        new_state["audit_events"] = audit_events
        return new_state

    # Persist SHA-256 on active DocumentRequest once preflight passes
    if db_session is not None and request_uuid is not None:
        doc_req = await db_session.get(DocumentRequest, request_uuid)
        if doc_req is not None:
            doc_req.file_sha256 = file_sha256
            if doc_req.status == RequestStatus.PENDING.value:
                doc_req.status = RequestStatus.RECEIVED.value
        await db_session.flush()

    if page_texts and not new_state.get("raw_text"):
        new_state["raw_text"] = "\n---PAGE---\n".join(page_texts)
    if page_texts:
        new_state["page_texts"] = page_texts

    audit_events.append(
        {
            "action": "PREFLIGHT_PASSED",
            "actor": "node_preflight",
            "details": {"file_sha256": file_sha256, "pages": len(page_texts) or 1},
        }
    )
    new_state["halt"] = False
    new_state["audit_events"] = audit_events
    return new_state
