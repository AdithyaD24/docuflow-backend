"""`ocr` queue: ocrmypdf + Tesseract (spec §8; Phase 8). Soft limit 10 min, hard 12 min.

OCR runs through the same version pipeline as page operations (`PdfOpRun`): the recognized
file becomes a new version, its text is re-extracted into `document_pages`, and annotations
carry over page for page. Only the queue (CPU-heavy, low concurrency) and the limits differ.
"""

from __future__ import annotations

import uuid

from celery import Task

from app.worker.celery_app import celery_app
from app.worker.pipelines.pdf_ops import PdfOpRun
from app.worker.tasks.ingest import _is_transient, default_deps


@celery_app.task(
    bind=True,
    name="app.worker.tasks.ocr.run_ocr",
    soft_time_limit=600,
    time_limit=720,
    autoretry_for=(),
)
def run_ocr(self: Task, job_id: str) -> None:  # type: ignore[type-arg]
    run = PdfOpRun(uuid.UUID(job_id), default_deps())
    try:
        run.run()
    except Exception as exc:
        if _is_transient(exc) and self.request.retries < (self.max_retries or 0):
            raise self.retry(exc=exc, countdown=min(600, 2 ** (self.request.retries + 2))) from exc
        run.fail_unexpectedly("Text recognition failed; please try again")
        raise
