"""Ingest orchestration (spec §8): moves one uploaded document from `uploading` to `ready`.

  verify object → ClamAV → sanitize + linearize → pages/text → thumbnails → version 1 → ready

Idempotent per job: a job that already reached a terminal state is a no-op, version 1 and the
page rows are written in the same transaction that marks the job succeeded, and every object key
is derived from the job id, so a retry overwrites its own partial uploads.
"""

from __future__ import annotations

import tempfile
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.logging import get_logger
from app.db.uuid7 import uuid7
from app.models import (
    ActivityLog,
    Document,
    DocumentPage,
    DocumentVersion,
    Notification,
    ProcessingJob,
)
from app.models.enums import DocumentStatus, JobStatus, JobType
from app.pdf.errors import PdfRejectedError
from app.pdf.extract import render_thumbnails
from app.pdf.sanitize import SanitizeLimits
from app.realtime.events import doc_channel, job_channel, notification_event, user_channel
from app.scanning.clamav import Scanner
from app.storage import keys
from app.worker.errors import PermanentError
from app.worker.pipelines.processing import (
    Infected,
    Processed,
    check_magic,
    form_field_rows,
    sanitize_and_extract,
    scan,
)

log = get_logger(__name__)


class WorkerStorage(Protocol):
    def object_size(self, key: str) -> int | None: ...
    def download_file(self, key: str, dest: str) -> None: ...
    def upload_file(self, src: str, key: str) -> None: ...
    def put_png(self, key: str, data: bytes) -> None: ...
    def delete_object(self, key: str) -> None: ...
    def delete_prefix(self, prefix: str) -> int: ...


Publish = Callable[[list[str], str, dict[str, Any]], None]
SessionFactory = Callable[[], AbstractContextManager[Session]]


class JobCancelledError(Exception):
    pass


@dataclass
class IngestDeps:
    settings: Settings
    session: SessionFactory
    storage: WorkerStorage
    scanner: Scanner | None
    publish: Publish
    # Sends an OCR job to the `ocr` queue; None turns automatic OCR of scans off.
    enqueue_ocr: Callable[[uuid.UUID], str] | None = None


def _now() -> datetime:
    return datetime.now(UTC)


class IngestRun:
    def __init__(self, job_id: uuid.UUID, deps: IngestDeps) -> None:
        self.job_id = job_id
        self.d = deps
        self.document_id: uuid.UUID | None = None
        self.workspace_id: uuid.UUID | None = None
        self.owner_id: uuid.UUID | None = None
        self.upload_key = ""

    # ------------------------------------------------------------ state helpers

    def _channels(self) -> list[str]:
        chans = [job_channel(self.job_id)]
        if self.document_id:
            chans.append(doc_channel(self.document_id))
        return chans

    def _progress(self, progress: int, *, doc_status: DocumentStatus | None = None) -> None:
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id)
            if job is None or job.status is JobStatus.CANCELLED:
                raise JobCancelledError
            job.progress = progress
            if doc_status and self.document_id:
                doc = s.get(Document, self.document_id)
                if doc is not None:
                    doc.status = doc_status
        self.d.publish(
            self._channels(),
            "job.progress",
            {"job_id": self.job_id, "document_id": self.document_id, "progress": progress},
        )

    def _fail(
        self,
        *,
        code: str,
        message: str,
        doc_status: DocumentStatus = DocumentStatus.FAILED,
        notify: str | None = "document.failed",
        extra: dict[str, Any] | None = None,
    ) -> None:
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id)
            if job is not None and not job.status.is_terminal:
                job.status = JobStatus.FAILED
                job.error = message
                job.result = {"code": code, **(extra or {})}
                job.finished_at = _now()
            doc = s.get(Document, self.document_id) if self.document_id else None
            if doc is not None:
                doc.status = doc_status
            note: Notification | None = None
            if notify and self.owner_id:
                note = Notification(
                    id=uuid7(),
                    user_id=self.owner_id,
                    type=notify,
                    payload={
                        "document_id": str(self.document_id),
                        "name": doc.name if doc else None,
                        "code": code,
                        **(extra or {}),
                    },
                    read_at=None,
                    created_at=_now(),
                )
                s.add(note)
            if doc is not None:
                s.add(
                    ActivityLog(
                        id=uuid7(),
                        workspace_id=self.workspace_id,
                        document_id=self.document_id,
                        actor_id=None,
                        action=notify or "document.failed",
                        metadata_={"code": code, **(extra or {})},
                    )
                )
        payload = {"job_id": self.job_id, "document_id": self.document_id, "code": code}
        self.d.publish(self._channels(), "job.failed", payload)
        if note is not None:
            # Same shape as GET /notifications items, so the bell can show it as is.
            self.d.publish(
                [user_channel(note.user_id)], "notification.new", notification_event(note)
            )
        log.info("ingest_failed", job_id=str(self.job_id), code=code)

    # ------------------------------------------------------------ run

    def run(self) -> None:
        if not self._start():
            return
        try:
            with tempfile.TemporaryDirectory(prefix="ingest-") as tmp:
                self._process(Path(tmp))
        except JobCancelledError:
            self._mark_document_after_cancel()
            log.info("ingest_cancelled", job_id=str(self.job_id))
        except PdfRejectedError as exc:
            self._fail(code=exc.code, message=exc.message)
        except PermanentError as exc:
            self._fail(code="processing_failed", message=str(exc))

    def fail_unexpectedly(self, reason: str) -> None:
        """Called by the task wrapper when retries are exhausted or an unknown error escaped."""
        self._load_ids()
        self._fail(code="processing_failed", message=reason)

    def _load_ids(self) -> None:
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id)
            if job is None or job.document_id is None:
                return
            doc = s.get(Document, job.document_id)
            self.document_id = job.document_id
            self.upload_key = str((job.params or {}).get("upload_key", ""))
            if doc is not None:
                self.workspace_id, self.owner_id = doc.workspace_id, doc.owner_id

    def _start(self) -> bool:
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id, with_for_update=True)
            if job is None or job.status.is_terminal:
                return False
            doc = s.get(Document, job.document_id) if job.document_id else None
            if doc is None or doc.deleted_at is not None:
                job.status = JobStatus.CANCELLED
                job.finished_at = _now()
                return False
            job.status = JobStatus.RUNNING
            job.attempts += 1
            job.started_at = job.started_at or _now()
            doc.status = DocumentStatus.SCANNING
            self.document_id, self.workspace_id, self.owner_id = (
                doc.id,
                doc.workspace_id,
                doc.owner_id,
            )
            self.upload_key = str(job.params.get("upload_key", ""))
        return True

    def _mark_document_after_cancel(self) -> None:
        with self.d.session() as s:
            doc = s.get(Document, self.document_id) if self.document_id else None
            if doc is not None and doc.status is not DocumentStatus.READY:
                doc.status = DocumentStatus.FAILED

    def _process(self, tmp: Path) -> None:
        settings = self.d.settings
        assert self.document_id  # noqa: S101 — set by _start()
        assert self.workspace_id  # noqa: S101
        assert self.owner_id  # noqa: S101

        # 1. The object exists and is within limits.
        size = self.d.storage.object_size(self.upload_key)
        if size is None:
            raise PermanentError("The uploaded file is missing")
        if size == 0 or size > settings.upload_max_bytes:
            raise PdfRejectedError("too_large" if size else "empty", "The file size is not allowed")
        raw = tmp / "upload.pdf"
        self.d.storage.download_file(self.upload_key, str(raw))
        self._progress(10)

        # 2. Malware scan first, before anything parses the file and regardless of its type:
        #    a renamed .exe must be quarantined as malware, not just rejected as "not a PDF".
        infected = scan(raw, self.d.scanner)
        if isinstance(infected, Infected):
            self._fail(
                code="malware_detected",
                message="The file was flagged by the malware scanner",
                doc_status=DocumentStatus.QUARANTINED,
                notify="document.quarantined",
                extra={"signature": infected.signature},
            )
            return
        check_magic(raw)
        self._progress(30, doc_status=DocumentStatus.PROCESSING)

        # 3. Sanitize, linearize, extract text and geometry.
        processed = sanitize_and_extract(
            raw,
            tmp,
            limits=SanitizeLimits(
                max_pages=settings.pdf_max_pages, max_objects=settings.pdf_max_objects
            ),
        )
        self._progress(50)

        # 4. Upload version 1 and thumbnails (keys pinned to the job id → retry-safe).
        version_key = keys.version_key(self.workspace_id, self.document_id, 1, self.job_id)
        self.d.storage.upload_file(str(processed.path), version_key)
        thumb_keys = self._upload_thumbnails(processed)

        # 5. One transaction: version, pages, document ready, job succeeded.
        self._finish(processed, version_key, thumb_keys)
        try:
            self.d.storage.delete_object(self.upload_key)
        except Exception:  # orphan cleanup will retry
            log.warning("upload_cleanup_failed", job_id=str(self.job_id))

    def _upload_thumbnails(self, processed: Processed) -> dict[int, str]:
        assert self.document_id  # noqa: S101
        assert self.workspace_id  # noqa: S101
        total = len(processed.extract.pages)
        thumb_keys: dict[int, str] = {}
        step = max(1, total // 8)
        for index, png in render_thumbnails(processed.path):
            key = keys.thumbnail_key(self.workspace_id, self.document_id, 1, index)
            self.d.storage.put_png(key, png)
            thumb_keys[index] = key
            if index % step == 0:
                self._progress(50 + int(40 * (index + 1) / total))
        return thumb_keys

    def _finish(self, processed: Processed, version_key: str, thumb_keys: dict[int, str]) -> None:
        extract, report = processed.extract, processed.report
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id, with_for_update=True)
            if job is None or job.status is JobStatus.CANCELLED:
                raise JobCancelledError
            doc = s.get(Document, self.document_id)
            if doc is None:
                raise JobCancelledError
            version = DocumentVersion(
                id=uuid7(),
                document_id=doc.id,
                version_number=1,
                storage_key=version_key,
                sha256=processed.sha256,
                size_bytes=processed.size_bytes,
                page_count=len(extract.pages),
                created_by=doc.owner_id,
                change_summary="Original upload",
                source_job_id=job.id,
            )
            s.add(version)
            s.flush()
            s.add_all(
                DocumentPage(
                    id=uuid7(),
                    version_id=version.id,
                    page_index=p.index,
                    width_pt=p.width_pt,
                    height_pt=p.height_pt,
                    rotation=p.rotation,
                    thumbnail_key=thumb_keys.get(p.index),
                    text_content=p.text or None,
                )
                for p in extract.pages
            )
            s.add_all(form_field_rows(version.id, processed.fields))
            ocr_job = self._queue_ocr(s, doc, version) if extract.is_scanned else None
            doc.current_version_id = version.id
            doc.page_count = len(extract.pages)
            doc.size_bytes = processed.size_bytes
            doc.is_scanned = extract.is_scanned
            doc.status = DocumentStatus.READY
            result = {
                "version_id": str(version.id),
                "page_count": len(extract.pages),
                "is_scanned": extract.is_scanned,
                "form_fields": len(processed.fields),
                "ocr_job_id": str(ocr_job.id) if ocr_job else None,
                "removed_active_content": report.removed_actions
                + int(report.removed_javascript_names)
                + int(report.removed_xfa),
                "has_embedded_files": report.has_embedded_files,
                "repaired": report.repaired,
            }
            job.status = JobStatus.SUCCEEDED
            job.progress = 100
            job.result = result
            job.finished_at = _now()
            s.add(
                ActivityLog(
                    id=uuid7(),
                    workspace_id=doc.workspace_id,
                    document_id=doc.id,
                    actor_id=doc.owner_id,
                    action="document.uploaded",
                    metadata_={"version": 1, "page_count": len(extract.pages)},
                )
            )
        payload = {"job_id": self.job_id, "document_id": self.document_id, **result}
        self.d.publish(self._channels(), "job.completed", payload)
        self.d.publish(self._channels(), "document.ready", payload)
        if ocr_job is not None:
            self._dispatch_ocr(ocr_job.id)
        log.info("ingest_succeeded", job_id=str(self.job_id), pages=result["page_count"])

    def _queue_ocr(
        self, s: Session, doc: Document, version: DocumentVersion
    ) -> ProcessingJob | None:
        """A scan gets an OCR job in the same transaction that makes it ready (spec §8)."""
        settings = self.d.settings
        if self.d.enqueue_ocr is None or not settings.ocr_auto_on_ingest:
            return None
        job = ProcessingJob(
            id=uuid7(),
            document_id=doc.id,
            user_id=doc.owner_id,
            job_type=JobType.OCR,
            status=JobStatus.QUEUED,
            progress=0,
            params={
                "base_version_id": str(version.id),
                "language": settings.ocr_default_language,
                "automatic": True,
            },
            attempts=0,
        )
        s.add(job)
        return job

    def _dispatch_ocr(self, job_id: uuid.UUID) -> None:
        assert self.d.enqueue_ocr  # noqa: S101
        try:
            task_id = self.d.enqueue_ocr(job_id)
        except Exception:  # the document is ready either way; "Make searchable" retries it
            log.warning("ocr_dispatch_failed", job_id=str(job_id))
            with self.d.session() as s:
                job = s.get(ProcessingJob, job_id)
                if job is not None and job.status is JobStatus.QUEUED:
                    job.status = JobStatus.FAILED
                    job.error = "Couldn't queue text recognition"
                    job.finished_at = _now()
            return
        with self.d.session() as s:
            job = s.get(ProcessingJob, job_id)
            if job is not None:
                job.celery_task_id = task_id
