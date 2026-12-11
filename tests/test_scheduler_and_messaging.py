from __future__ import annotations

import base64
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
from zoneinfo import ZoneInfo

import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from backend.app.adapters.email import (
    MockEmailProvider,
    ResendEmailProvider,
    build_checklist_email_content,
)
from backend.app.adapters.whatsapp import (
    MetaWhatsAppProvider,
    MockWhatsAppProvider,
)
from backend.app.db.models import AuditLog, Client, DocumentRequest
from backend.app.db.schemas import ClientTier, DocType, RequestStatus
from backend.app.db.session import get_db
from backend.app.main import MediaDownloader, create_app
from backend.app.scheduler.tasks import (
    IST_TZ,
    is_ist_business_hours,
    next_ist_business_window,
    run_daily_chase_and_escalations_async,
    seed_compliance_requests_async,
)
from backend.app.services.debounce import InMemoryBurstDebouncer
from tests.test_workflow_e2e import make_sharp_image_bytes


class _DummyDownloader(MediaDownloader):
    def __init__(self, img_bytes: bytes) -> None:
        self.img_bytes = img_bytes

    async def download_whatsapp_media(self, media_id=None, media_url=None):
        return self.img_bytes, "image/png"

    async def download_url(self, url: str) -> bytes:
        return self.img_bytes


def _sign_payload(raw_bytes: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.mark.asyncio
async def test_whatsapp_webhook_challenge_and_hmac_sha256_verification(
    db_session, memory_storage
):
    secret = "meta_super_secret_key_2026"
    client = Client(
        name="HMAC Client",
        whatsapp_number="+919811112222",
        pan="AAAAA1111A",
    )
    db_session.add(client)
    await db_session.flush()

    debouncer = InMemoryBurstDebouncer(ttl_seconds=60)
    dispatched: list[dict] = []
    app = create_app(
        storage_dep=lambda: memory_storage,
        debouncer_dep=lambda: debouncer,
        downloader_dep=lambda: _DummyDownloader(make_sharp_image_bytes()),
        pipeline_dispatcher=lambda p: dispatched.append(p),
        debounce_scheduler=lambda cid, ttl: None,
        whatsapp_app_secret=secret,
        app_env="production",
    )

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db

    body_dict = {
        "messages": [
            {
                "id": "wamid.HMAC_01",
                "from": "919811112222",
                "filing_period": "2026-04",
                "type": "image",
                "image": {"id": "m1", "mime_type": "image/png", "filename": "doc.png"},
            }
        ]
    }
    raw_body = json.dumps(body_dict).encode("utf-8")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        # GET challenge valid & invalid
        ok_chal = await ac.get(
            "/webhooks/whatsapp",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "ca_verify_token",
                "hub.challenge": "987654",
            },
        )
        assert ok_chal.status_code == 200
        assert ok_chal.text == "987654"

        bad_chal = await ac.get(
            "/webhooks/whatsapp",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong_token",
                "hub.challenge": "987654",
            },
        )
        assert bad_chal.status_code == 403

        # Missing signature -> 403
        r_missing = await ac.post(
            "/webhooks/whatsapp",
            content=raw_body,
            headers={"Content-Type": "application/json"},
        )
        assert r_missing.status_code == 403

        # Invalid signature -> 403
        r_invalid = await ac.post(
            "/webhooks/whatsapp",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=deadbeef",
            },
        )
        assert r_invalid.status_code == 403
        assert len(dispatched) == 0

        # Valid HMAC-SHA256 signature -> 200
        r_valid = await ac.post(
            "/webhooks/whatsapp",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": _sign_payload(raw_body, secret),
            },
        )
        assert r_valid.status_code == 200
        assert r_valid.json()["status"] == "accepted"
        assert len(dispatched) == 1

    # Strict validation in non-dev mode even if secret wasn't configured
    app_no_secret_prod = create_app(whatsapp_app_secret="", app_env="production")
    app_no_secret_prod.dependency_overrides[get_db] = override_db
    async with AsyncClient(
        transport=ASGITransport(app=app_no_secret_prod), base_url="http://testserver"
    ) as ac:
        r_strict = await ac.post(
            "/webhooks/whatsapp",
            content=raw_body,
            headers={"Content-Type": "application/json"},
        )
        assert r_strict.status_code == 403


@pytest.mark.asyncio
async def test_whatsapp_24h_session_vs_template_switching():
    captured_requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"messages": [{"id": "wamid.out.1"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        wa = MetaWhatsAppProvider(
            access_token="tok_123",
            phone_number_id="phone_999",
            http_client=http_client,
        )
        now = datetime(2026, 4, 28, 10, 0, tzinfo=timezone.utc)

        # 1. Within 24h (2 hours ago) -> free-form session text
        res_session = await wa.send_checklist_reminder(
            to_number="+91 98765 43210",
            client_name="Acme Traders",
            filing_period="2026-04",
            missing_docs=["BANK_STATEMENT", "GST_PURCHASE_INVOICE"],
            upload_link="https://portal.example.in/u/1",
            last_inbound_message_at=now - timedelta(hours=2),
            now=now,
            reminder_day=1,
        )
        assert res_session["mode"] == "session_text"
        assert captured_requests[0]["type"] == "text"
        assert "Bank Statement" in captured_requests[0]["text"]["body"]

        # 2. Exactly 24h ago -> Meta pre-approved template
        res_exact_24h = await wa.send_checklist_reminder(
            to_number="9876543210",
            client_name="Acme Traders",
            filing_period="2026-04",
            missing_docs=["BANK_STATEMENT"],
            upload_link="https://portal.example.in/u/1",
            last_inbound_message_at=now - timedelta(hours=24),
            now=now,
        )
        assert res_exact_24h["mode"] == "template"
        assert captured_requests[1]["type"] == "template"
        assert captured_requests[1]["template"]["name"] == "ca_doc_checklist_reminder"
        params = captured_requests[1]["template"]["components"][0]["parameters"]
        assert [p["text"] for p in params] == [
            "Acme Traders",
            "2026-04",
            "Bank Statement",
            "https://portal.example.in/u/1",
        ]

        # 3. Never messaged (None) -> Meta template
        res_none = await wa.send_checklist_reminder(
            to_number="9876543210",
            client_name="Acme Traders",
            filing_period="2026-04",
            missing_docs=["GST_SALES_INVOICE"],
            upload_link="https://portal.example.in/u/1",
            last_inbound_message_at=None,
            now=now,
        )
        assert res_none["mode"] == "template"


@pytest.mark.asyncio
async def test_email_adapter_resend_html_and_plain_text():
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"id": "email_123"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        emailer = ResendEmailProvider(
            api_key="re_test_key",
            from_address="docs@ca.in",
            http_client=http_client,
        )
        await emailer.send_checklist_reminder(
            to_email="accounts@client.in",
            client_name="Kiran & Sons",
            filing_period="2026-04",
            missing_docs=["BANK_STATEMENT", "GST_PURCHASE_INVOICE"],
            upload_link="https://portal.example.in/upload",
            reminder_day=4,
        )

    assert len(sent_payloads) == 1
    payload = sent_payloads[0]
    assert payload["to"] == ["accounts@client.in"]
    assert "Reminder (Day 4)" in payload["subject"]
    assert "<li>Bank Statement</li>" in payload["html"]
    assert "Kiran &amp; Sons" in payload["html"]
    assert "- Bank Statement" in payload["text"]


@pytest.mark.asyncio
async def test_compliance_seeding_idempotent_within_15_days(db_session):
    c_smb = Client(
        name="Seed SMB Co",
        tier=ClientTier.SMB.value,
        internal_due_day=10,
        is_active=True,
    )
    c_indiv = Client(
        name="Seed Individual",
        tier=ClientTier.INDIVIDUAL.value,
        internal_due_day=10,
        is_active=True,
    )
    c_inactive = Client(
        name="Inactive Co",
        tier=ClientTier.SMB.value,
        internal_due_day=10,
        is_active=False,
    )
    db_session.add_all([c_smb, c_indiv, c_inactive])
    await db_session.flush()

    # 16 days before 2026-05-10 is 2026-04-24 -> should NOT seed yet
    res_early = await seed_compliance_requests_async(
        db_session, now=datetime(2026, 4, 24, 4, 0, tzinfo=timezone.utc)
    )
    assert res_early["seeded_count"] == 0

    # 15 days before 2026-05-10 is 2026-04-25 -> seeds 3 SMB + 1 Individual = 4 rows
    res_seed = await seed_compliance_requests_async(
        db_session, now=datetime(2026, 4, 25, 4, 0, tzinfo=timezone.utc)
    )
    assert res_seed["seeded_count"] == 4

    # Running again same or next day is strictly idempotent
    res_dup = await seed_compliance_requests_async(
        db_session, now=datetime(2026, 4, 26, 4, 0, tzinfo=timezone.utc)
    )
    assert res_dup["seeded_count"] == 0
    assert res_dup["skipped_existing"] == 4


@pytest.mark.asyncio
async def test_consolidated_checklist_excludes_received_and_verified(db_session):
    # Monday 2026-04-27 11:00 IST (within Mon-Sat 09:30-19:30 IST)
    day1_ist = datetime(2026, 4, 27, 11, 0, tzinfo=IST_TZ)
    day0_ist = day1_ist - timedelta(days=1)

    client = Client(
        name="Consolidated Co",
        whatsapp_number="+919822223333",
        email="ops@consolidated.in",
        last_inbound_message_at=day1_ist - timedelta(hours=3),
    )
    db_session.add(client)
    await db_session.flush()

    # Two PENDING, one RECEIVED, one VERIFIED
    db_session.add_all(
        [
            DocumentRequest(
                client_id=client.id,
                filing_period="2026-04",
                doc_type="BANK_STATEMENT",
                internal_due_date=date(2026, 5, 10),
                status=RequestStatus.PENDING.value,
                is_seeded=True,
                seeded_at=day0_ist,
                error_codes=[],
            ),
            DocumentRequest(
                client_id=client.id,
                filing_period="2026-04",
                doc_type="GST_PURCHASE_INVOICE",
                internal_due_date=date(2026, 5, 10),
                status=RequestStatus.PENDING.value,
                is_seeded=True,
                seeded_at=day0_ist,
                error_codes=[],
            ),
            DocumentRequest(
                client_id=client.id,
                filing_period="2026-04",
                doc_type="GST_SALES_INVOICE",
                internal_due_date=date(2026, 5, 10),
                status=RequestStatus.VERIFIED.value,
                is_seeded=True,
                seeded_at=day0_ist,
                error_codes=[],
            ),
            DocumentRequest(
                client_id=client.id,
                filing_period="2026-04",
                doc_type="SIMPLE_RECEIPT",
                internal_due_date=date(2026, 5, 10),
                status=RequestStatus.RECEIVED.value,
                is_seeded=True,
                seeded_at=day0_ist,
                error_codes=[],
            ),
        ]
    )
    await db_session.flush()

    wa = MockWhatsAppProvider()
    em = MockEmailProvider()
    res = await run_daily_chase_and_escalations_async(
        db_session,
        whatsapp_provider=wa,
        email_provider=em,
        now=day1_ist,
    )

    assert len(res["reminded_groups"]) == 1
    assert res["reminded_groups"][0]["missing_docs"] == [
        "BANK_STATEMENT",
        "GST_PURCHASE_INVOICE",
    ]
    assert len(wa.sent_messages) == 1
    assert len(em.sent_emails) == 1
    wa_text = wa.sent_messages[0]["text"]
    assert "Bank Statement" in wa_text
    assert "GST Purchase Invoices" in wa_text
    assert "GST Sales Invoices" not in wa_text
    assert "Expense Receipts" not in wa_text


@pytest.mark.asyncio
async def test_day1_4_7_reminders_same_day_guard_and_day10_escalation(db_session):
    # Seeded Friday 2026-05-01 10:00 IST
    # Day 1 = Sat 2026-05-02, Day 4 = Tue 2026-05-05, Day 7 = Fri 2026-05-08, Day 10 = Mon 2026-05-11
    day0 = datetime(2026, 5, 1, 10, 0, tzinfo=IST_TZ)

    client = Client(
        name="Lifecycle Client",
        whatsapp_number="+919833334444",
        email="owner@lifecycle.in",
    )
    db_session.add(client)
    await db_session.flush()

    req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type="BANK_STATEMENT",
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        is_seeded=True,
        seeded_at=day0,
        reminder_count=0,
        error_codes=[],
    )
    db_session.add(req)
    await db_session.flush()

    wa = MockWhatsAppProvider()
    em = MockEmailProvider()

    # Day 0: no reminder
    r0 = await run_daily_chase_and_escalations_async(
        db_session, whatsapp_provider=wa, email_provider=em, now=day0
    )
    assert r0["reminded_groups"] == []
    assert len(wa.sent_messages) == 0

    # Day 1 (Sat 11:00 IST): Reminder #1
    day1 = day0 + timedelta(days=1, hours=1)
    r1 = await run_daily_chase_and_escalations_async(
        db_session, whatsapp_provider=wa, email_provider=em, now=day1
    )
    assert len(r1["reminded_groups"]) == 1
    assert r1["reminded_groups"][0]["reminder_day"] == 1
    await db_session.refresh(req)
    assert req.reminder_count == 1
    assert req.last_reminded_at is not None

    # Same-day worker restart at Day 1 + 3 hours -> skipped!
    r1_dup = await run_daily_chase_and_escalations_async(
        db_session,
        whatsapp_provider=wa,
        email_provider=em,
        now=day1 + timedelta(hours=3),
    )
    assert len(r1_dup["skipped_same_day"]) == 1
    assert len(wa.sent_messages) == 1

    # Day 2 (Mon 10:00 IST, skipping Sun): reminder_count == 1 -> no reminder
    day3 = day0 + timedelta(days=3)
    r3 = await run_daily_chase_and_escalations_async(
        db_session, whatsapp_provider=wa, email_provider=em, now=day3
    )
    assert r3["reminded_groups"] == []
    assert len(wa.sent_messages) == 1

    # Day 4 (Tue 10:00 IST): Reminder #2
    day4 = day0 + timedelta(days=4)
    r4 = await run_daily_chase_and_escalations_async(
        db_session, whatsapp_provider=wa, email_provider=em, now=day4
    )
    assert r4["reminded_groups"][0]["reminder_day"] == 4
    await db_session.refresh(req)
    assert req.reminder_count == 2
    assert len(wa.sent_messages) == 2

    # Day 7 (Fri 10:00 IST): Reminder #3
    day7 = day0 + timedelta(days=7)
    r7 = await run_daily_chase_and_escalations_async(
        db_session, whatsapp_provider=wa, email_provider=em, now=day7
    )
    assert r7["reminded_groups"][0]["reminder_day"] == 7
    await db_session.refresh(req)
    assert req.reminder_count == 3
    assert len(wa.sent_messages) == 3

    # Day 10 (Mon 10:00 IST): Escalate, ZERO client messages sent!
    day10 = day0 + timedelta(days=10)
    r10 = await run_daily_chase_and_escalations_async(
        db_session, whatsapp_provider=wa, email_provider=em, now=day10
    )
    assert r10["reminded_groups"] == []
    assert r10["escalated_requests"] == [str(req.id)]
    assert len(wa.sent_messages) == 3  # unchanged!
    assert len(em.sent_emails) == 3  # unchanged!

    await db_session.refresh(req)
    assert req.status == RequestStatus.ESCALATED.value

    esc_logs = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.request_id == req.id,
                AuditLog.action == "ESCALATED_DAY_10",
            )
        )
    ).scalars().all()
    assert len(esc_logs) == 1


@pytest.mark.asyncio
async def test_ist_quiet_hours_guard_and_deferral(db_session):
    # Check helper transitions:
    # 1. Mon 09:30 IST -> valid
    mon_open = datetime(2026, 4, 27, 9, 30, tzinfo=IST_TZ)
    assert is_ist_business_hours(mon_open) is True

    # 2. Tue 23:00 IST (11:00 PM) -> invalid, defers to Wed 09:30 IST
    tue_night = datetime(2026, 4, 28, 23, 0, tzinfo=IST_TZ)
    assert is_ist_business_hours(tue_night) is False
    assert next_ist_business_window(tue_night) == datetime(
        2026, 4, 29, 9, 30, tzinfo=IST_TZ
    )

    # 3. Sat 20:00 IST -> skips Sunday, defers to Mon 09:30 IST
    sat_night = datetime(2026, 5, 2, 20, 0, tzinfo=IST_TZ)
    assert is_ist_business_hours(sat_night) is False
    assert next_ist_business_window(sat_night) == datetime(
        2026, 5, 4, 9, 30, tzinfo=IST_TZ
    )

    # 4. Sunday 11:00 IST -> defers to Mon 09:30 IST
    sun_morning = datetime(2026, 5, 3, 11, 0, tzinfo=IST_TZ)
    assert is_ist_business_hours(sun_morning) is False
    assert next_ist_business_window(sun_morning) == datetime(
        2026, 5, 4, 9, 30, tzinfo=IST_TZ
    )

    # End-to-end deferral in chase task: seeded Sat, evaluated Sun 11:00 IST -> deferred!
    client = Client(
        name="Quiet Hours Client",
        whatsapp_number="+919844445555",
        email="qh@client.in",
    )
    db_session.add(client)
    await db_session.flush()

    req = DocumentRequest(
        client_id=client.id,
        filing_period="2026-04",
        doc_type="BANK_STATEMENT",
        internal_due_date=date(2026, 5, 10),
        status=RequestStatus.PENDING.value,
        is_seeded=True,
        seeded_at=sun_morning - timedelta(days=1),
        reminder_count=0,
        error_codes=[],
    )
    db_session.add(req)
    await db_session.flush()

    wa = MockWhatsAppProvider()
    em = MockEmailProvider()
    deferred: list[datetime] = []

    res_sun = await run_daily_chase_and_escalations_async(
        db_session,
        whatsapp_provider=wa,
        email_provider=em,
        now=sun_morning,
        defer_callback=lambda eta: deferred.append(eta),
    )
    assert len(res_sun["deferred_etas"]) == 1
    assert len(deferred) == 1
    assert deferred[0] == datetime(2026, 5, 4, 9, 30, tzinfo=IST_TZ)
    assert len(wa.sent_messages) == 0
    assert len(em.sent_emails) == 0
    await db_session.refresh(req)
    assert req.reminder_count == 0
    assert req.last_reminded_at is None

    # Now run at Monday 09:30 IST -> delivers Day 1 reminder!
    mon_morning = datetime(2026, 5, 4, 9, 30, tzinfo=IST_TZ)
    res_mon = await run_daily_chase_and_escalations_async(
        db_session,
        whatsapp_provider=wa,
        email_provider=em,
        now=mon_morning,
    )
    assert len(res_mon["reminded_groups"]) == 1
    assert len(wa.sent_messages) == 1
    assert len(em.sent_emails) == 1
    await db_session.refresh(req)
    assert req.reminder_count == 1
