from __future__ import annotations

import asyncio
import calendar
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Optional
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.adapters.email import EmailProvider, get_email_provider
from backend.app.adapters.storage import S3StorageBackend
from backend.app.adapters.whatsapp import WhatsAppProvider, get_whatsapp_provider
from backend.app.config import get_settings
from backend.app.db.models import AuditLog, Client, DocumentRequest
from backend.app.db.schemas import ClientTier, DocType, RequestStatus
from backend.app.db.session import get_session_factory
from backend.app.graph.workflow import build_document_workflow
from backend.app.scheduler.celery_app import celery_app
from backend.app.services.debounce import RedisBurstDebouncer, format_combined_burst_reply


IST_TZ = ZoneInfo("Asia/Kolkata")
BUSINESS_START_TIME = time(9, 30)
BUSINESS_END_TIME = time(19, 30)
SEED_WINDOW_DAYS = 15


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_ist(dt: Optional[datetime] = None) -> datetime:
    base = _ensure_utc(dt or datetime.now(timezone.utc))
    return base.astimezone(IST_TZ)


def is_ist_business_hours(now: Optional[datetime] = None) -> bool:
    """Return True iff `now` falls in Mon-Sat, 09:30-19:30 Asia/Kolkata."""
    ist_dt = _to_ist(now)
    # weekday(): 0=Mon .. 5=Sat, 6=Sun
    if ist_dt.weekday() == 6:
        return False
    t = ist_dt.time()
    return BUSINESS_START_TIME <= t < BUSINESS_END_TIME


def next_ist_business_window(now: Optional[datetime] = None) -> datetime:
    """Return the next valid Mon-Sat 09:30-19:30 Asia/Kolkata timestamp."""
    ist_dt = _to_ist(now)
    if is_ist_business_hours(ist_dt):
        return ist_dt

    if ist_dt.weekday() < 6 and ist_dt.time() < BUSINESS_START_TIME:
        candidate = ist_dt.replace(hour=9, minute=30, second=0, microsecond=0)
    else:
        candidate = (ist_dt + timedelta(days=1)).replace(
            hour=9, minute=30, second=0, microsecond=0
        )

    while candidate.weekday() == 6:
        candidate += timedelta(days=1)
    return candidate


def default_required_doc_types_for_tier(tier: str) -> list[str]:
    if str(tier).upper() == ClientTier.INDIVIDUAL.value:
        return [DocType.BANK_STATEMENT.value]
    return [
        DocType.BANK_STATEMENT.value,
        DocType.GST_PURCHASE_INVOICE.value,
        DocType.GST_SALES_INVOICE.value,
    ]


def compute_target_compliance_cycle(
    today_ist: date, internal_due_day: int
) -> Optional[tuple[date, str]]:
    """Return `(internal_due_date, filing_period)` if a due date is within 15 days.

    Filing period corresponds to the preceding calendar month (e.g. due date 2026-05-10
    chases April `2026-04` compliance documents).
    """
    clamped_day = max(1, min(31, int(internal_due_day or 10)))

    # Candidate due months: current month and next month
    cur_y, cur_m = today_ist.year, today_ist.month
    next_y, next_m = (cur_y + 1, 1) if cur_m == 12 else (cur_y, cur_m + 1)

    for year, month in ((cur_y, cur_m), (next_y, next_m)):
        max_day = calendar.monthrange(year, month)[1]
        due_dt = date(year, month, min(clamped_day, max_day))
        days_until = (due_dt - today_ist).days
        if 0 <= days_until <= SEED_WINDOW_DAYS:
            prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
            return due_dt, f"{prev_y:04d}-{prev_m:02d}"

    return None


async def seed_compliance_requests_async(
    db_session: AsyncSession,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Daily seeding: create idempotent PENDING document_requests 15 days before due date."""
    now_utc = _ensure_utc(now or datetime.now(timezone.utc))
    today_ist = now_utc.astimezone(IST_TZ).date()

    clients = (
        await db_session.execute(select(Client).where(Client.is_active.is_(True)))
    ).scalars().all()

    seeded_count = 0
    skipped_existing = 0

    for client in clients:
        cycle = compute_target_compliance_cycle(today_ist, client.internal_due_day)
        if cycle is None:
            continue
        due_dt, filing_period = cycle
        doc_types = client.required_doc_types or default_required_doc_types_for_tier(
            client.tier
        )

        for doc_type in doc_types:
            existing = (
                await db_session.execute(
                    select(DocumentRequest).where(
                        DocumentRequest.client_id == client.id,
                        DocumentRequest.filing_period == filing_period,
                        DocumentRequest.doc_type == doc_type,
                        DocumentRequest.is_seeded.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                skipped_existing += 1
                continue

            req = DocumentRequest(
                client_id=client.id,
                filing_period=filing_period,
                doc_type=doc_type,
                internal_due_date=due_dt,
                status=RequestStatus.PENDING.value,
                is_seeded=True,
                seeded_at=now_utc,
                reminder_count=0,
                error_codes=[],
            )
            db_session.add(req)
            await db_session.flush()
            db_session.add(
                AuditLog(
                    request_id=req.id,
                    action="SEEDED_COMPLIANCE_REQUEST",
                    actor="scheduler_tasks",
                    details={
                        "client_id": str(client.id),
                        "filing_period": filing_period,
                        "doc_type": doc_type,
                        "internal_due_date": due_dt.isoformat(),
                    },
                )
            )
            seeded_count += 1

    await db_session.flush()
    return {
        "seeded_count": seeded_count,
        "skipped_existing": skipped_existing,
        "today_ist": today_ist.isoformat(),
    }


def _determine_reminder_stage(
    age_days: int, current_count: int
) -> Optional[tuple[int, int]]:
    """Map days elapsed since seeding and reminder_count to `(day_stage, target_count)`."""
    if age_days >= 7 and current_count < 3:
        return 7, 3
    if age_days >= 4 and current_count < 2:
        return 4, 2
    if age_days >= 1 and current_count < 1:
        return 1, 1
    return None


async def run_daily_chase_and_escalations_async(
    db_session: AsyncSession,
    *,
    whatsapp_provider: Optional[WhatsAppProvider] = None,
    email_provider: Optional[EmailProvider] = None,
    now: Optional[datetime] = None,
    defer_callback: Optional[Callable[[datetime], Any]] = None,
) -> dict[str, Any]:
    """Execute Day 1/4/7 consolidated checklists and Day 10 escalations with IST guard."""
    settings = get_settings()
    now_utc = _ensure_utc(now or datetime.now(timezone.utc))
    today_ist = now_utc.astimezone(IST_TZ).date()

    wa = whatsapp_provider or get_whatsapp_provider()
    em = email_provider or get_email_provider()

    stmt = (
        select(DocumentRequest, Client)
        .join(Client, DocumentRequest.client_id == Client.id)
        .where(
            DocumentRequest.status == RequestStatus.PENDING.value,
            DocumentRequest.parent_request_id.is_(None),
            Client.is_active.is_(True),
        )
        .order_by(DocumentRequest.created_at.asc())
    )
    rows = (await db_session.execute(stmt)).all()

    grouped: dict[tuple[uuid.UUID, str], tuple[Client, list[DocumentRequest]]] = {}
    for req, client in rows:
        key = (client.id, req.filing_period)
        if key not in grouped:
            grouped[key] = (client, [])
        grouped[key][1].append(req)

    reminded_groups: list[dict[str, Any]] = []
    escalated_requests: list[str] = []
    deferred_etas: list[str] = []
    skipped_same_day: list[str] = []

    for (client_id, filing_period), (client, pending_reqs) in grouped.items():
        escalate_list: list[DocumentRequest] = []
        remind_list: list[DocumentRequest] = []

        for req in pending_reqs:
            anchor_dt = req.seeded_at or req.created_at or now_utc
            anchor_ist_date = _ensure_utc(anchor_dt).astimezone(IST_TZ).date()
            age_days = (today_ist - anchor_ist_date).days
            if age_days >= 10:
                escalate_list.append(req)
            elif age_days >= 1:
                remind_list.append(req)

        # Day 10 Escalation: STOP messaging client, transition to ESCALATED, write audit_logs
        if escalate_list:
            for req in escalate_list:
                req.status = RequestStatus.ESCALATED.value
                escalated_requests.append(str(req.id))
                db_session.add(
                    AuditLog(
                        request_id=req.id,
                        action="ESCALATED_DAY_10",
                        actor="scheduler_tasks",
                        details={
                            "client_id": str(client_id),
                            "filing_period": filing_period,
                            "doc_type": req.doc_type,
                            "escalated_on_ist": today_ist.isoformat(),
                        },
                    )
                )
            await db_session.flush()

        if not remind_list:
            continue

        # Same-day IST calendar guard: never double-message on the same IST day
        already_reminded_today = any(
            req.last_reminded_at is not None
            and _ensure_utc(req.last_reminded_at).astimezone(IST_TZ).date() == today_ist
            for req in remind_list
        )
        if already_reminded_today:
            skipped_same_day.append(f"{client_id}:{filing_period}")
            continue

        max_age = max(
            (today_ist - _ensure_utc(r.seeded_at or r.created_at or now_utc).astimezone(IST_TZ).date()).days
            for r in remind_list
        )
        min_count = min(r.reminder_count for r in remind_list)
        stage_info = _determine_reminder_stage(max_age, min_count)
        if stage_info is None:
            continue

        day_stage, target_count = stage_info

        # IST Business-Hours Guard (Mon-Sat, 09:30-19:30 IST)
        if not is_ist_business_hours(now_utc):
            eta_ist = next_ist_business_window(now_utc)
            deferred_etas.append(eta_ist.isoformat())
            if defer_callback is not None:
                res = defer_callback(eta_ist)
                if hasattr(res, "__await__"):
                    await res
            continue

        # Build ONE consolidated missing-doc checklist per (client_id, filing_period)
        missing_docs: list[str] = []
        seen_docs: set[str] = set()
        for r in remind_list:
            if r.doc_type not in seen_docs:
                seen_docs.add(r.doc_type)
                missing_docs.append(r.doc_type)

        upload_link = (
            f"{settings.upload_portal_base_url}?client_id={client.id}&period={filing_period}"
        )

        channels_used: list[str] = []
        if client.whatsapp_number:
            await wa.send_checklist_reminder(
                to_number=client.whatsapp_number,
                client_name=client.name,
                filing_period=filing_period,
                missing_docs=missing_docs,
                upload_link=upload_link,
                last_inbound_message_at=client.last_inbound_message_at,
                now=now_utc,
                reminder_day=day_stage,
            )
            channels_used.append("whatsapp")

        if client.email:
            await em.send_checklist_reminder(
                to_email=client.email,
                client_name=client.name,
                filing_period=filing_period,
                missing_docs=missing_docs,
                upload_link=upload_link,
                reminder_day=day_stage,
            )
            channels_used.append("email")

        for req in remind_list:
            req.reminder_count = target_count
            req.last_reminded_at = now_utc

        db_session.add(
            AuditLog(
                request_id=remind_list[0].id,
                action=f"REMINDER_DAY_{day_stage}_SENT",
                actor="scheduler_tasks",
                details={
                    "client_id": str(client.id),
                    "filing_period": filing_period,
                    "missing_docs": missing_docs,
                    "channels": channels_used,
                    "reminder_count": target_count,
                },
            )
        )
        await db_session.flush()

        reminded_groups.append(
            {
                "client_id": str(client.id),
                "filing_period": filing_period,
                "reminder_day": day_stage,
                "missing_docs": missing_docs,
                "channels": channels_used,
            }
        )

    return {
        "reminded_groups": reminded_groups,
        "escalated_requests": escalated_requests,
        "deferred_etas": deferred_etas,
        "skipped_same_day": skipped_same_day,
    }


@celery_app.task(name="seed_compliance_requests")
def seed_compliance_requests() -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await seed_compliance_requests_async(session)
            await session.commit()
            return result

    return asyncio.run(_run())


@celery_app.task(name="run_daily_chase_and_escalations")
def run_daily_chase_and_escalations() -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        session_factory = get_session_factory()
        async with session_factory() as session:
            def _defer(eta_ist: datetime) -> None:
                run_daily_chase_and_escalations.apply_async(
                    eta=eta_ist.astimezone(timezone.utc)
                )

            result = await run_daily_chase_and_escalations_async(
                session, defer_callback=_defer
            )
            await session.commit()
            return result

    return asyncio.run(_run())


@celery_app.task(name="process_document_pipeline")
def process_document_pipeline(
    *,
    request_id: str,
    client_id: str,
    raw_file_uri: str,
    filing_period: str,
    doc_type: str,
) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        session_factory = get_session_factory()
        storage = S3StorageBackend()
        wa = get_whatsapp_provider()

        async with session_factory() as session:
            client = await session.get(Client, uuid.UUID(client_id))
            profile: dict[str, Any] = {}
            if client is not None:
                profile = {
                    "id": str(client.id),
                    "name": client.name,
                    "gstin": client.gstin,
                    "pan": client.pan,
                    "dob_or_incorp_date": client.dob_or_incorp_date,
                    "account_last4": client.account_last4,
                    "tier": client.tier,
                    "whatsapp_number": client.whatsapp_number,
                    "email": client.email,
                }

            async def _send_reply(cid: str, msg: str) -> None:
                if client and client.whatsapp_number:
                    if wa.is_within_24h_session(client.last_inbound_message_at):
                        await wa.send_text_message(client.whatsapp_number, msg)

            workflow = build_document_workflow(
                db_session=session,
                storage=storage,
                send_client_message=_send_reply,
            )
            res = await workflow.ainvoke(
                {
                    "request_id": request_id,
                    "client_id": client_id,
                    "client_profile": profile,
                    "filing_period": filing_period,
                    "doc_type": doc_type,
                    "raw_file_uri": raw_file_uri,
                }
            )
            await session.commit()
            return {
                "request_id": request_id,
                "status": res.get("status"),
                "halt": res.get("halt", False),
                "halt_reason": res.get("halt_reason"),
            }

    return asyncio.run(_run())


@celery_app.task(name="flush_client_burst_debounce")
def flush_client_burst_debounce(*, client_id: str) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        debouncer = RedisBurstDebouncer()
        items = await debouncer.pop_all(client_id)
        if not items:
            return {"client_id": client_id, "flushed_count": 0}

        reply_text = format_combined_burst_reply(items)
        session_factory = get_session_factory()
        wa = get_whatsapp_provider()
        async with session_factory() as session:
            client = await session.get(Client, uuid.UUID(client_id))
            if client and client.whatsapp_number and wa.is_within_24h_session(
                client.last_inbound_message_at
            ):
                await wa.send_text_message(client.whatsapp_number, reply_text)
        return {
            "client_id": client_id,
            "flushed_count": len(items),
            "reply_text": reply_text,
        }

    return asyncio.run(_run())
