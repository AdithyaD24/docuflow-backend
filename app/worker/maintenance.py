"""Scheduled housekeeping (spec §8 Beat schedules). Each function is idempotent and bounded."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, update

from app.core.config import Settings
from app.core.logging import get_logger
from app.db.session import sync_session
from app.models import Document, ProcessingJob
from app.models.enums import DocumentStatus, JobStatus
from app.storage import keys, s3

log = get_logger(__name__)
BATCH = 200


def purge_trash(settings: Settings, *, now: datetime | None = None) -> int:
    """Hard-delete documents trashed more than `trash_retention_days` ago, with their objects."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=settings.trash_retention_days)
    with sync_session() as s:
        docs = s.scalars(select(Document).where(Document.deleted_at < cutoff).limit(BATCH)).all()
        targets = [(d.id, d.workspace_id) for d in docs]
    purged = 0
    for doc_id, ws_id in targets:
        # Objects first: if this crashes, the row survives and the next run retries.
        s3.delete_prefix(keys.document_prefix(ws_id, doc_id))
        s3.delete_object(keys.upload_key(ws_id, doc_id))
        with sync_session() as s:
            s.execute(update(Document).where(Document.id == doc_id).values(current_version_id=None))
            s.execute(delete(Document).where(Document.id == doc_id))
        purged += 1
    if purged:
        log.info("trash_purged", count=purged)
    return purged


def clean_orphan_uploads(settings: Settings, *, now: datetime | None = None) -> int:
    """Remove documents stuck in `uploading` (the browser never completed) and their bytes."""
    cutoff = (now or datetime.now(UTC)) - timedelta(hours=settings.orphan_upload_hours)
    with sync_session() as s:
        docs = s.scalars(
            select(Document)
            .where(Document.status == DocumentStatus.UPLOADING, Document.created_at < cutoff)
            .limit(BATCH)
        ).all()
        targets = [(d.id, d.workspace_id) for d in docs]
    for doc_id, ws_id in targets:
        key = keys.upload_key(ws_id, doc_id)
        s3.abort_multipart_uploads(key)
        s3.delete_object(key)
        with sync_session() as s:
            s.execute(
                delete(Document).where(
                    Document.id == doc_id, Document.status == DocumentStatus.UPLOADING
                )
            )
    if targets:
        log.info("orphan_uploads_cleaned", count=len(targets))
    return len(targets)


def reconcile_stuck_jobs(settings: Settings, *, now: datetime | None = None) -> int:
    """Fail jobs that have been queued/running far longer than any task's hard time limit
    (e.g. the worker was killed mid-task and the message was lost)."""
    cutoff = (now or datetime.now(UTC)) - timedelta(minutes=settings.stuck_job_minutes)
    with sync_session() as s:
        jobs = s.scalars(
            select(ProcessingJob)
            .where(
                ProcessingJob.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
                ProcessingJob.created_at < cutoff,
            )
            .with_for_update(skip_locked=True)
            .limit(BATCH)
        ).all()
        for job in jobs:
            job.status = JobStatus.FAILED
            job.error = "Timed out; please try again"
            job.result = {"code": "timed_out"}
            job.finished_at = datetime.now(UTC)
            if job.document_id:
                doc = s.get(Document, job.document_id)
                if doc is not None and doc.status in {
                    DocumentStatus.SCANNING,
                    DocumentStatus.PROCESSING,
                }:
                    doc.status = DocumentStatus.FAILED
        count = len(jobs)
    if count:
        log.warning("stuck_jobs_failed", count=count)
    return count
