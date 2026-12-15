"""`ingest` queue: scan → sanitize → linearize → pages → thumbnails → text (spec §8)."""

from __future__ import annotations

import uuid
from typing import Any

from celery import Task

from app.core.config import get_settings
from app.db.session import sync_session
from app.realtime.events import publish
from app.scanning.clamav import ClamdScanner
from app.storage import s3
from app.worker.celery_app import celery_app
from app.worker.errors import TransientError
from app.worker.pipelines.ingest import IngestDeps, IngestRun


class S3WorkerStorage:
    def object_size(self, key: str) -> int | None:
        return s3.object_size(key)

    def download_file(self, key: str, dest: str) -> None:
        s3.download_file(key, dest)

    def upload_file(self, src: str, key: str) -> None:
        s3.upload_file(src, key)

    def put_png(self, key: str, data: bytes) -> None:
        s3.put_bytes(key, data, content_type="image/png")

    def delete_object(self, key: str) -> None:
        s3.delete_object(key)

    def delete_prefix(self, prefix: str) -> int:
        return s3.delete_prefix(prefix)


def default_deps() -> IngestDeps:
    settings = get_settings()
    return IngestDeps(
        settings=settings,
        session=sync_session,
        storage=S3WorkerStorage(),
        scanner=(
            ClamdScanner(settings.clamav_host, settings.clamav_port)
            if settings.clamav_enabled
            else None
        ),
        publish=publish,
        enqueue_ocr=enqueue_ocr,
    )


OCR_TASK = "app.worker.tasks.ocr.run_ocr"


def enqueue_ocr(job_id: uuid.UUID) -> str:
    """By name, so ingest workers don't import the OCR stack."""
    result: Any = celery_app.send_task(OCR_TASK, args=(str(job_id),), queue="ocr")
    return str(result.id)


def _is_transient(exc: BaseException) -> bool:
    from botocore.exceptions import BotoCoreError, ClientError  # noqa: PLC0415
    from sqlalchemy.exc import OperationalError  # noqa: PLC0415

    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        return code.startswith("5") or code in {"SlowDown", "RequestTimeout", "InternalError"}
    return isinstance(exc, (TransientError, BotoCoreError, OperationalError, ConnectionError))


@celery_app.task(
    bind=True,
    name="app.worker.tasks.ingest.ingest_document",
    soft_time_limit=600,
    time_limit=720,
    autoretry_for=(),  # retries are decided below so the job row stays accurate
)
def ingest_document(self: Task, job_id: str) -> None:  # type: ignore[type-arg]
    run = IngestRun(uuid.UUID(job_id), default_deps())
    try:
        run.run()
    except Exception as exc:
        if _is_transient(exc) and self.request.retries < (self.max_retries or 0):
            raise self.retry(exc=exc, countdown=min(600, 2 ** (self.request.retries + 2))) from exc
        run.fail_unexpectedly("Processing failed; please try uploading again")
        raise


def enqueue_ingest(job_id: uuid.UUID) -> str:
    result: Any = ingest_document.apply_async(args=(str(job_id),), queue="ingest")
    return str(result.id)
