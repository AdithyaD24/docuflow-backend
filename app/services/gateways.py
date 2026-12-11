"""Ports the API services use for object storage and job dispatch.

Real implementations wrap boto3 (sync, run in a worker thread) and Celery; tests use fakes.
"""

from __future__ import annotations

import uuid
from typing import Protocol

import anyio

from app.storage import s3


class UploadStorage(Protocol):
    async def presign_put(self, key: str, *, ttl: int) -> str: ...
    async def create_multipart(self, key: str) -> str: ...
    async def presign_part(
        self, key: str, upload_id: str, part_number: int, *, ttl: int
    ) -> str: ...
    async def complete_multipart(
        self, key: str, upload_id: str, parts: list[tuple[int, str]]
    ) -> None: ...
    async def object_size(self, key: str) -> int | None: ...
    async def delete(self, key: str) -> None: ...
    def presign_get(self, key: str, *, download_name: str | None, ttl: int) -> str: ...


class JobDispatcher(Protocol):
    def enqueue_ingest(self, job_id: uuid.UUID) -> str: ...
    def revoke(self, celery_task_id: str) -> None: ...


class S3UploadStorage:
    async def presign_put(self, key: str, *, ttl: int) -> str:
        return s3.presign_put(key, ttl=ttl)  # local signing, no network

    async def create_multipart(self, key: str) -> str:
        return await anyio.to_thread.run_sync(s3.create_multipart_upload, key)

    async def presign_part(self, key: str, upload_id: str, part_number: int, *, ttl: int) -> str:
        return s3.presign_upload_part(key, upload_id, part_number, ttl=ttl)

    async def complete_multipart(
        self, key: str, upload_id: str, parts: list[tuple[int, str]]
    ) -> None:
        await anyio.to_thread.run_sync(s3.complete_multipart_upload, key, upload_id, parts)

    async def object_size(self, key: str) -> int | None:
        return await anyio.to_thread.run_sync(s3.object_size, key)

    async def delete(self, key: str) -> None:
        await anyio.to_thread.run_sync(s3.delete_object, key)

    def presign_get(self, key: str, *, download_name: str | None, ttl: int) -> str:
        return s3.presign_get(key, download_name=download_name, ttl=ttl)


INGEST_TASK = "app.worker.tasks.ingest.ingest_document"


class CeleryJobDispatcher:
    """Sends tasks by name so the API process never imports worker code (PyMuPDF, pikepdf)."""

    def enqueue_ingest(self, job_id: uuid.UUID) -> str:
        from app.worker.celery_app import celery_app  # noqa: PLC0415

        result = celery_app.send_task(INGEST_TASK, args=(str(job_id),), queue="ingest")
        return str(result.id)

    def revoke(self, celery_task_id: str) -> None:
        from app.worker.celery_app import celery_app  # noqa: PLC0415

        celery_app.control.revoke(celery_task_id)  # queued tasks are dropped; running ones
        # notice the cancelled job row at their next checkpoint
