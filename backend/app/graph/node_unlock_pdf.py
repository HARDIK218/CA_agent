from __future__ import annotations

from datetime import date, datetime
import io
import re
from typing import Any, Callable, Optional, Sequence
import uuid

import pikepdf
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.adapters.storage import StorageBackend
from backend.app.core.security import decrypt_secret, encrypt_secret
from backend.app.db.models import AuditLog, Client, ClientCredential, DocumentRequest
from backend.app.db.schemas import ErrorCode, RequestStatus
from backend.app.graph.state import DocumentState


PDF_LOCKED_CLIENT_MESSAGE = (
    "This PDF is password-protected. Please reply with an unlocked copy of the file so we can process it."
)


class PdfLockedError(Exception):
    """Raised when a PDF cannot be unlocked using any available credentials or rules."""


def _coerce_date(value: date | datetime | str | None) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        # Handle ISO YYYY-MM-DD first, then DD/MM/YYYY or DD-MM-YYYY
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y"):
            try:
                return datetime.strptime(cleaned, fmt).date()
            except ValueError:
                continue
    return None


def generate_indian_pdf_password_candidates(
    *,
    name: Optional[str] = None,
    pan: Optional[str] = None,
    dob_or_incorp_date: date | datetime | str | None = None,
    account_last4: Optional[str] = None,
) -> list[str]:
    """Generate deterministic Indian bank/financial PDF password candidates.

    Order of attempts:
    1. PAN (uppercase & lowercase)
    2. DOB / Incorporation date (DDMMYYYY, DDMMYY)
    3. first4_name_upper + DDMM & first4_name_lower + DDMM
    4. account_last4 & first4_name + account_last4
    """
    candidates: list[str] = []
    seen: set[str] = set()

    def add(pwd: Optional[str]) -> None:
        if pwd and pwd not in seen:
            seen.add(pwd)
            candidates.append(pwd)

    if pan:
        clean_pan = pan.strip()
        add(clean_pan.upper())
        add(clean_pan.lower())

    parsed_dob = _coerce_date(dob_or_incorp_date)
    if parsed_dob is not None:
        ddmmyyyy = parsed_dob.strftime("%d%m%Y")
        ddmmyy = parsed_dob.strftime("%d%m%y")
        add(ddmmyyyy)
        add(ddmmyy)
    else:
        ddmm = None

    # Extract first 4 characters of name (alpha-only primary, alnum fallback)
    first4_variants: list[str] = []
    if name:
        alpha_only = re.sub(r"[^A-Za-z]", "", name)
        if alpha_only:
            first4_variants.append(alpha_only[:4])
        alnum_only = re.sub(r"[^A-Za-z0-9]", "", name)
        if alnum_only and alnum_only[:4] not in first4_variants:
            first4_variants.append(alnum_only[:4])

    if parsed_dob is not None and first4_variants:
        ddmm = parsed_dob.strftime("%d%m")
        for f4 in first4_variants:
            add(f"{f4.upper()}{ddmm}")
            add(f"{f4.lower()}{ddmm}")

    if account_last4:
        acct4 = account_last4.strip()
        add(acct4)
        for f4 in first4_variants:
            add(f"{f4.upper()}{acct4}")
            add(f"{f4.lower()}{acct4}")

    return candidates


def unlock_pdf_bytes(
    pdf_bytes: bytes,
    passwords: Sequence[str] = (),
) -> tuple[bytes, Optional[str], bool]:
    """Attempt to open PDF bytes and return `(unlocked_bytes, matched_password, was_encrypted)`.

    Raises `PdfLockedError` if the PDF is password-protected and none of the candidate
    passwords open it.
    """
    try:
        with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
            if not pdf.is_encrypted:
                return pdf_bytes, None, False
            out = io.BytesIO()
            pdf.save(out)
            return out.getvalue(), "", True
    except pikepdf.PasswordError:
        pass

    for candidate in passwords:
        if candidate is None:
            continue
        try:
            with pikepdf.open(io.BytesIO(pdf_bytes), password=candidate) as pdf:
                out = io.BytesIO()
                pdf.save(out)
                return out.getvalue(), candidate, True
        except pikepdf.PasswordError:
            continue

    raise PdfLockedError("All DB and rule-based PDF password attempts failed.")


def _to_uuid(value: str | uuid.UUID | None) -> Optional[uuid.UUID]:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


async def unlock_pdf_node(
    state: DocumentState,
    *,
    db_session: Optional[AsyncSession] = None,
    storage: Optional[StorageBackend] = None,
    send_client_message: Optional[Callable[[str, str], Any]] = None,
    fernet_key: Optional[str] = None,
) -> DocumentState:
    """Node 1: Resolve PDF encryption via stored Fernet credentials or deterministic Indian rules."""
    new_state: DocumentState = dict(state)
    errors = list(new_state.get("errors", []))
    audit_events = list(new_state.get("audit_events", []))

    pdf_bytes = new_state.get("file_bytes")
    raw_uri = new_state.get("raw_file_uri", "")
    if pdf_bytes is None:
        if storage is None or not raw_uri:
            raise ValueError("Either state['file_bytes'] or storage + raw_file_uri must be provided")
        pdf_bytes = await storage.get_bytes(raw_uri)

    if not pdf_bytes.startswith(b"%PDF"):
        # Non-PDF uploads (e.g. PNG/JPEG WhatsApp photos) proceed directly to preflight
        new_state["file_bytes"] = pdf_bytes
        new_state["unlocked_file_uri"] = raw_uri
        new_state["is_pdf_unlocked"] = True
        new_state["halt"] = False
        new_state["audit_events"] = audit_events
        return new_state

    # 1. Check if unencrypted (or let corrupted PDFs fall through to preflight legibility)
    try:
        unlocked_bytes, matched_pwd, was_encrypted = unlock_pdf_bytes(pdf_bytes, passwords=())
        new_state["file_bytes"] = unlocked_bytes
        new_state["is_pdf_unlocked"] = True
        new_state["halt"] = False
        if not was_encrypted:
            new_state["unlocked_file_uri"] = raw_uri
        elif storage is not None:
            unlocked_key = _build_unlocked_key(new_state)
            new_state["unlocked_file_uri"] = await storage.put_bytes(
                unlocked_key, unlocked_bytes, content_type="application/pdf"
            )
        audit_events.append(
            {
                "action": "PDF_UNLOCK_CHECK",
                "actor": "node_unlock_pdf",
                "details": {"was_encrypted": was_encrypted, "method": "none_needed"},
            }
        )
        new_state["audit_events"] = audit_events
        return new_state
    except pikepdf.PdfError:
        # Corrupted PDF -> pass to preflight to log ERR_UNREADABLE_SCAN cleanly
        new_state["file_bytes"] = pdf_bytes
        new_state["unlocked_file_uri"] = raw_uri
        new_state["is_pdf_unlocked"] = True
        new_state["halt"] = False
        new_state["audit_events"] = audit_events
        return new_state
    except PdfLockedError:
        pass

    client_uuid = _to_uuid(new_state.get("client_id"))
    request_uuid = _to_uuid(new_state.get("request_id"))
    doc_type = new_state.get("doc_type", "BANK_STATEMENT")

    # 2. Fetch and decrypt stored client_credentials
    db_passwords: list[str] = []
    if db_session is not None and client_uuid is not None:
        stmt = select(ClientCredential).where(ClientCredential.client_id == client_uuid)
        result = await db_session.execute(stmt)
        creds = result.scalars().all()
        for cred in creds:
            try:
                decrypted = decrypt_secret(cred.encrypted_password, fernet_key=fernet_key)
                if decrypted not in db_passwords:
                    db_passwords.append(decrypted)
            except ValueError:
                continue

    if db_passwords:
        try:
            unlocked_bytes, matched_pwd, _ = unlock_pdf_bytes(pdf_bytes, passwords=db_passwords)
            return await _finalize_unlocked_state(
                new_state,
                unlocked_bytes=unlocked_bytes,
                method="db_credential",
                storage=storage,
                audit_events=audit_events,
                db_session=db_session,
                request_uuid=request_uuid,
            )
        except PdfLockedError:
            pass

    # 3. Generate deterministic Indian profile candidates
    profile = dict(new_state.get("client_profile") or {})
    if not profile and db_session is not None and client_uuid is not None:
        client_obj = await db_session.get(Client, client_uuid)
        if client_obj is not None:
            profile = {
                "name": client_obj.name,
                "pan": client_obj.pan,
                "dob_or_incorp_date": client_obj.dob_or_incorp_date,
                "account_last4": client_obj.account_last4,
            }

    rule_candidates = [
        pwd
        for pwd in generate_indian_pdf_password_candidates(
            name=profile.get("name"),
            pan=profile.get("pan"),
            dob_or_incorp_date=profile.get("dob_or_incorp_date"),
            account_last4=profile.get("account_last4"),
        )
        if pwd not in db_passwords
    ]

    if rule_candidates:
        try:
            unlocked_bytes, matched_pwd, _ = unlock_pdf_bytes(
                pdf_bytes, passwords=rule_candidates
            )
            # Encrypt & persist newly discovered working password
            if db_session is not None and client_uuid is not None and matched_pwd:
                encrypted_pwd = encrypt_secret(matched_pwd, fernet_key=fernet_key)
                db_session.add(
                    ClientCredential(
                        client_id=client_uuid,
                        doc_type=doc_type,
                        encrypted_password=encrypted_pwd,
                    )
                )
                await db_session.flush()

            return await _finalize_unlocked_state(
                new_state,
                unlocked_bytes=unlocked_bytes,
                method="deterministic_rule",
                storage=storage,
                audit_events=audit_events,
                db_session=db_session,
                request_uuid=request_uuid,
            )
        except PdfLockedError:
            pass

    # 4. Failure Fallback (v1): halt, keep status = 'PENDING', log ERR_PDF_LOCKED, notify client
    err_entry = {
        "code": ErrorCode.ERR_PDF_LOCKED.value,
        "row_index": None,
        "message": PDF_LOCKED_CLIENT_MESSAGE,
    }
    errors.append(err_entry)
    audit_events.append(
        {
            "action": "PDF_UNLOCK_FAILED",
            "actor": "node_unlock_pdf",
            "details": err_entry,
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
                action="PDF_UNLOCK_FAILED",
                actor="node_unlock_pdf",
                details=err_entry,
            )
        )
        await db_session.flush()

    if send_client_message is not None and new_state.get("client_id"):
        maybe_coro = send_client_message(str(new_state["client_id"]), PDF_LOCKED_CLIENT_MESSAGE)
        if hasattr(maybe_coro, "__await__"):
            await maybe_coro

    new_state["is_pdf_unlocked"] = False
    new_state["halt"] = True
    new_state["halt_reason"] = ErrorCode.ERR_PDF_LOCKED.value
    new_state["status"] = RequestStatus.PENDING.value
    new_state["errors"] = errors
    new_state["client_reply_message"] = PDF_LOCKED_CLIENT_MESSAGE
    new_state["audit_events"] = audit_events
    return new_state


def _build_unlocked_key(state: DocumentState) -> str:
    client_id = state.get("client_id", "unknown")
    filing_period = state.get("filing_period", "unknown")
    request_id = state.get("request_id") or str(uuid.uuid4())
    return f"unlocked/{client_id}/{filing_period}/{request_id}.pdf"


async def _finalize_unlocked_state(
    state: DocumentState,
    *,
    unlocked_bytes: bytes,
    method: str,
    storage: Optional[StorageBackend],
    audit_events: list[dict[str, Any]],
    db_session: Optional[AsyncSession],
    request_uuid: Optional[uuid.UUID],
) -> DocumentState:
    unlocked_uri = state.get("raw_file_uri")
    if storage is not None:
        unlocked_key = _build_unlocked_key(state)
        unlocked_uri = await storage.put_bytes(
            unlocked_key, unlocked_bytes, content_type="application/pdf"
        )

    audit_events.append(
        {
            "action": "PDF_UNLOCKED",
            "actor": "node_unlock_pdf",
            "details": {"method": method, "unlocked_file_uri": unlocked_uri},
        }
    )

    if db_session is not None and request_uuid is not None:
        doc_req = await db_session.get(DocumentRequest, request_uuid)
        if doc_req is not None:
            doc_req.unlocked_file_uri = unlocked_uri
        db_session.add(
            AuditLog(
                request_id=request_uuid,
                action="PDF_UNLOCKED",
                actor="node_unlock_pdf",
                details={"method": method, "unlocked_file_uri": unlocked_uri},
            )
        )
        await db_session.flush()

    state["file_bytes"] = unlocked_bytes
    state["unlocked_file_uri"] = unlocked_uri
    state["is_pdf_unlocked"] = True
    state["halt"] = False
    state["audit_events"] = audit_events
    return state
