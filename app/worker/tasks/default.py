"""`default` queue: email, notifications, cleanup (Beat schedules)."""

from __future__ import annotations

from app.worker.celery_app import celery_app


@celery_app.task(name="app.worker.tasks.default.ping")
def ping() -> str:
    """Smoke test for broker + worker wiring: `celery -A app.worker call …default.ping`."""
    return "pong"
