from __future__ import annotations

from celery import Celery
from celery.schedules import crontab

from backend.app.config import get_settings


def create_celery_app() -> Celery:
    """Create and configure the Celery application with Redis broker and IST Beat schedule."""
    settings = get_settings()
    app = Celery(
        "ca_doc_chase",
        broker=settings.celery_broker_url,
        backend=settings.celery_result_backend,
        include=["backend.app.scheduler.tasks"],
    )
    app.conf.update(
        timezone="Asia/Kolkata",
        enable_utc=True,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        beat_schedule={
            "daily-compliance-seeding-ist": {
                "task": "seed_compliance_requests",
                "schedule": crontab(hour=9, minute=30),
            },
            "daily-compliance-chase-ist": {
                "task": "run_daily_chase_and_escalations",
                "schedule": crontab(hour=10, minute=0),
            },
        },
    )
    return app


celery_app = create_celery_app()
