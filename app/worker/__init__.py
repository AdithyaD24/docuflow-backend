"""`celery -A app.worker …` resolves `app.worker.celery_app`."""

from app.worker.celery_app import celery_app

app = celery_app

__all__ = ["app", "celery_app"]
