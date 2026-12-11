from datetime import date
import io
import uuid

import pikepdf
import pytest
from sqlalchemy import select

from backend.app.core.security import decrypt_secret, encrypt_secret
from backend.app.db.models import AuditLog, Client, ClientCredential, DocumentRequest
from backend.app.db.schemas import ErrorCode, RequestStatus
from backend.app.graph.node_unlock_pdf import (
    PDF_LOCKED_CLIENT_MESSAGE,
    generate_indian_pdf_password_candidates,
    unlock_pdf_node,
)
from tests.conftest import make_sample_pdf


def _assert_pdf_is_unlocked(pdf_bytes: bytes) -> None:
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        assert not pdf.is_encrypted
        assert len(pdf.pages) == 1


@pytest.mark.asyncio
async def test_unencrypted_pdf_passes_directly(db_session, memory_storage):
    client = Client(name="Rohan Mehta", pan="ABCDE1234F", dob_or_incorp_date=date(1990, 8, 15))
    db_session.add(client)
    await db_session.flush()

    raw_bytes = make_sample_pdf(password=None)
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/plain.pdf", raw_bytes
    )

    state = {
        "request_id": str(uuid.uuid4()),
        "client_id": str(client.id),
        "filing_period": "2026-04",
        "doc_type": "BANK_STATEMENT",
        "raw_file_uri": raw_uri,
    }
    result = await unlock_pdf_node(state, db_session=db_session, storage=memory_storage)

    assert result["is_pdf_unlocked"] is True
    assert result["halt"] is False
    assert result["unlocked_file_uri"] == raw_uri
    _assert_pdf_is_unlocked(result["file_bytes"])


@pytest.mark.asyncio
async def test_encrypted_pdf_unlocked_via_db_fernet_password(
    db_session, memory_storage, fernet_key
):
    client = Client(name="Priya Nair", pan="FGHIJ5678K", dob_or_incorp_date=date(1988, 3, 21))
    db_session.add(client)
    await db_session.flush()

    secret_pwd = "CustomBank#991"
    db_session.add(
        ClientCredential(
            client_id=client.id,
            doc_type="BANK_STATEMENT",
            encrypted_password=encrypt_secret(secret_pwd, fernet_key=fernet_key),
        )
    )
    await db_session.flush()

    locked_bytes = make_sample_pdf(password=secret_pwd)
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/locked.pdf", locked_bytes
    )

    state = {
        "request_id": str(uuid.uuid4()),
        "client_id": str(client.id),
        "filing_period": "2026-04",
        "doc_type": "BANK_STATEMENT",
        "raw_file_uri": raw_uri,
    }
    result = await unlock_pdf_node(
        state, db_session=db_session, storage=memory_storage, fernet_key=fernet_key
    )

    assert result["is_pdf_unlocked"] is True
    assert result["halt"] is False
    assert result["unlocked_file_uri"].startswith("s3://test-ca-docs/unlocked/")
    _assert_pdf_is_unlocked(result["file_bytes"])
    stored_unlocked = await memory_storage.get_bytes(result["unlocked_file_uri"])
    _assert_pdf_is_unlocked(stored_unlocked)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "password_rule_value",
    [
        "ABCDE1234F",     # PAN uppercase
        "abcde1234f",     # PAN lowercase
        "15081990",       # DOB DDMMYYYY
        "150890",         # DOB DDMMYY
        "RAJE1508",       # first4_name_upper + DDMM
        "raje1508",       # first4_name_lower + DDMM
        "7890",           # account_last4
        "RAJE7890",       # first4_name_upper + account_last4
    ],
)
async def test_encrypted_pdf_unlocked_via_indian_rules_and_persisted(
    db_session, memory_storage, fernet_key, password_rule_value
):
    client = Client(
        name="Rajesh Kumar",
        pan="ABCDE1234F",
        dob_or_incorp_date=date(1990, 8, 15),
        account_last4="7890",
    )
    db_session.add(client)
    await db_session.flush()

    doc_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type="BANK_STATEMENT",
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        error_codes=[],
    )
    db_session.add(doc_req)
    await db_session.flush()

    locked_bytes = make_sample_pdf(password=password_rule_value)
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/stmt.pdf", locked_bytes
    )

    state = {
        "request_id": str(doc_req.id),
        "client_id": str(client.id),
        "filing_period": "2026-04",
        "doc_type": "BANK_STATEMENT",
        "raw_file_uri": raw_uri,
    }
    result = await unlock_pdf_node(
        state, db_session=db_session, storage=memory_storage, fernet_key=fernet_key
    )

    assert result["is_pdf_unlocked"] is True
    assert result["halt"] is False
    _assert_pdf_is_unlocked(result["file_bytes"])

    # Verify working password was encrypted and persisted in client_credentials
    creds = (
        await db_session.execute(
            select(ClientCredential).where(ClientCredential.client_id == client.id)
        )
    ).scalars().all()
    assert len(creds) == 1
    assert creds[0].encrypted_password != password_rule_value
    assert decrypt_secret(creds[0].encrypted_password, fernet_key=fernet_key) == password_rule_value


@pytest.mark.asyncio
async def test_locked_pdf_fallback_halts_and_notifies_client(
    db_session, memory_storage, fernet_key
):
    client = Client(
        name="Vikram Shah",
        pan="WXYZP9999Q",
        dob_or_incorp_date=date(1985, 1, 5),
        account_last4="1122",
    )
    db_session.add(client)
    await db_session.flush()

    doc_req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type="BANK_STATEMENT",
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        error_codes=[],
    )
    db_session.add(doc_req)
    await db_session.flush()

    locked_bytes = make_sample_pdf(password="UnknownSecret!2026")
    raw_uri = await memory_storage.put_bytes(
        f"raw/{client.id}/2026-04/unknown_lock.pdf", locked_bytes
    )

    sent_messages: list[tuple[str, str]] = []

    async def mock_send(client_id: str, msg: str) -> None:
        sent_messages.append((client_id, msg))

    state = {
        "request_id": str(doc_req.id),
        "client_id": str(client.id),
        "filing_period": "2026-04",
        "doc_type": "BANK_STATEMENT",
        "raw_file_uri": raw_uri,
    }
    result = await unlock_pdf_node(
        state,
        db_session=db_session,
        storage=memory_storage,
        send_client_message=mock_send,
        fernet_key=fernet_key,
    )

    assert result["is_pdf_unlocked"] is False
    assert result["halt"] is True
    assert result["halt_reason"] == ErrorCode.ERR_PDF_LOCKED.value
    assert result["status"] == RequestStatus.PENDING.value
    assert result["client_reply_message"] == PDF_LOCKED_CLIENT_MESSAGE
    assert any(e["code"] == ErrorCode.ERR_PDF_LOCKED.value for e in result["errors"])

    await db_session.refresh(doc_req)
    assert doc_req.status == RequestStatus.PENDING.value
    assert any(e["code"] == ErrorCode.ERR_PDF_LOCKED.value for e in doc_req.error_codes)

    logs = (
        await db_session.execute(select(AuditLog).where(AuditLog.request_id == doc_req.id))
    ).scalars().all()
    assert len(logs) == 1
    assert logs[0].action == "PDF_UNLOCK_FAILED"
    assert sent_messages == [(str(client.id), PDF_LOCKED_CLIENT_MESSAGE)]


def test_password_candidate_generator_order():
    candidates = generate_indian_pdf_password_candidates(
        name="A. B. Sharma",
        pan="abcde1234f",
        dob_or_incorp_date=date(1992, 11, 7),
        account_last4="4321",
    )
    assert candidates[0] == "ABCDE1234F"
    assert candidates[1] == "abcde1234f"
    assert "07111992" in candidates
    assert "071192" in candidates
    assert "ABSH0711" in candidates
    assert "absh0711" in candidates
    assert "4321" in candidates
    assert "ABSH4321" in candidates
