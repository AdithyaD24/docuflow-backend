"""Ports the API services use for object storage and job dispatch.

Real implementations wrap boto3 (sync, run in a worker thread) and Celery; tests use fakes.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any, Protocol

import anyio
from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.core.redis import get_redis
from app.realtime.events import build_event
from app.storage import s3

log = get_logger(__name__)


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
    def enqueue_pdf_op(self, job_id: uuid.UUID) -> str: ...
    def enqueue_ocr(self, job_id: uuid.UUID) -> str: ...
    def enqueue_ai(self, job_id: uuid.UUID) -> str: ...
    def enqueue_question(self, message_id: uuid.UUID) -> str: ...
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
PDF_OP_TASK = "app.worker.tasks.pdf_ops.run_pdf_op"
OCR_TASK = "app.worker.tasks.ocr.run_ocr"
AI_JOB_TASK = "app.worker.tasks.ai.run_ai_job"
AI_QUESTION_TASK = "app.worker.tasks.ai.answer_question"


class CeleryJobDispatcher:
    """Sends tasks by name so the API process never imports worker code (PyMuPDF, pikepdf)."""

    def enqueue_ingest(self, job_id: uuid.UUID) -> str:
        from app.worker.celery_app import celery_app  # noqa: PLC0415

        result = celery_app.send_task(INGEST_TASK, args=(str(job_id),), queue="ingest")
        return str(result.id)

    def enqueue_pdf_op(self, job_id: uuid.UUID) -> str:
        from app.worker.celery_app import celery_app  # noqa: PLC0415

        result = celery_app.send_task(PDF_OP_TASK, args=(str(job_id),), queue="pdf_ops")
        return str(result.id)

    def enqueue_ocr(self, job_id: uuid.UUID) -> str:
        from app.worker.celery_app import celery_app  # noqa: PLC0415

        result = celery_app.send_task(OCR_TASK, args=(str(job_id),), queue="ocr")
        return str(result.id)

    def enqueue_ai(self, job_id: uuid.UUID) -> str:
        from app.worker.celery_app import celery_app  # noqa: PLC0415

        result = celery_app.send_task(AI_JOB_TASK, args=(str(job_id),), queue="ai")
        return str(result.id)

    def enqueue_question(self, message_id: uuid.UUID) -> str:
        from app.worker.celery_app import celery_app  # noqa: PLC0415

        result = celery_app.send_task(AI_QUESTION_TASK, args=(str(message_id),), queue="ai")
        return str(result.id)

    def revoke(self, celery_task_id: str) -> None:
        from app.worker.celery_app import celery_app  # noqa: PLC0415

        celery_app.control.revoke(celery_task_id)  # queued tasks are dropped; running ones
        # notice the cancelled job row at their next checkpoint


class EventPublisher(Protocol):
    """Realtime fan-out (spec §9). Called after the DB commit; the DB stays the source of truth."""

    async def publish(
        self, channels: list[str], event_type: str, payload: dict[str, Any]
    ) -> None: ...


class RedisEventPublisher:
    async def publish(self, channels: list[str], event_type: str, payload: dict[str, Any]) -> None:
        message = build_event(event_type, payload)
        try:
            redis = get_redis()
            for channel in channels:
                await redis.publish(channel, message)
        except (RedisError, OSError):
            # Best effort: clients resync with `?since=` on reconnect, so a lost event must
            # never fail a request that has already committed.
            log.warning("event_publish_failed", event_type=event_type)


class ChatStreamReader(Protocol):
    """Reads one chat answer's events (written by the `ai` worker, backend D-068)."""

    def events(
        self, message_id: uuid.UUID, *, max_wait: float
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]: ...


class RedisChatStreamReader:
    """Follows the Redis Stream `ai:chat:<message id>` from its start until `done`/`error`.

    Yields `("ping", {})` while waiting, so the SSE response can send keep-alives, and a
    synthetic `error` if nothing finishes within `max_wait` seconds.
    """

    BLOCK_MS = 15_000

    async def events(
        self, message_id: uuid.UUID, *, max_wait: float
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        redis = get_redis()
        key = f"ai:chat:{message_id}"
        last = "0-0"
        deadline = anyio.current_time() + max_wait
        while anyio.current_time() < deadline:
            try:
                raw: Any = await redis.xread({key: last}, count=100, block=self.BLOCK_MS)
                batch: list[tuple[str, list[tuple[str, dict[str, str]]]]] = raw or []
            except RedisError:
                yield "error", {"code": "ai_stream_unavailable", "detail": "Streaming failed"}
                return
            if not batch:
                yield "ping", {}
                continue
            for _, entries in batch:
                for entry_id, fields in entries:
                    last = entry_id
                    event = str(fields.get("event", "message"))
                    try:
                        data = json.loads(fields.get("data") or "{}")
                    except ValueError:
                        data = {}
                    yield event, data
                    if event in ("done", "error"):
                        return
        yield "error", {"code": "ai_timeout", "detail": "The answer took too long"}
