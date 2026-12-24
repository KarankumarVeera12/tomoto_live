"""Celery application configuration for async dispatch and periodic sweeps."""

from __future__ import annotations

from celery import Celery

from app.database import get_settings

settings = get_settings()

celery_app = Celery(
    "tomato_live",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=["app.workers.dispatch_worker"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    beat_schedule={
        "sweep-expired-offers-every-5s": {
            "task": "app.workers.dispatch_worker.sweep_expired_offers_task",
            "schedule": 5.0,
        },
        "sweep-offline-riders-every-15s": {
            "task": "app.workers.dispatch_worker.sweep_offline_riders_task",
            "schedule": 15.0,
        },
    },
)
