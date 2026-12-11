"""Background-job status and cancellation (spec §7: GET /jobs/{id}, POST /jobs/{id}/cancel)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.core.errors import ConflictError, NotFoundError
from app.models import ProcessingJob, User
from app.models.enums import DocumentStatus, JobStatus, JobType
from app.permissions import Action, can
from app.permissions.resolver import load_document_grants
from app.repositories.documents import DocumentRepository
from app.repositories.sql import SqlUnitOfWork
from app.services.gateways import JobDispatcher


class JobService:
    def __init__(
        self, *, repo: DocumentRepository, uow: SqlUnitOfWork, dispatcher: JobDispatcher
    ) -> None:
        self.repo = repo
        self.uow = uow
        self.dispatcher = dispatcher

    async def _visible(
        self, actor: User, job_id: uuid.UUID, *, for_update: bool = False
    ) -> ProcessingJob:
        job = await self.repo.get_job(job_id, for_update=for_update)
        if job is None:
            raise NotFoundError("Job not found", code="job_not_found")
        if job.user_id == actor.id:
            return job
        if job.document_id is not None:
            grants = await load_document_grants(
                self.repo.session, user_id=actor.id, document_id=job.document_id
            )
            if can(grants, Action.DOCUMENT_READ):
                return job
        raise NotFoundError("Job not found", code="job_not_found")

    async def get(self, actor: User, job_id: uuid.UUID) -> ProcessingJob:
        return await self._visible(actor, job_id)

    async def cancel(self, actor: User, job_id: uuid.UUID) -> ProcessingJob:
        job = await self._visible(actor, job_id, for_update=True)
        if job.user_id != actor.id:
            raise NotFoundError("Job not found", code="job_not_found")
        if job.status.is_terminal:
            raise ConflictError("The job has already finished", code="job_finished")
        job.status = JobStatus.CANCELLED
        job.finished_at = datetime.now(UTC)
        if job.job_type is JobType.INGEST and job.document_id:
            doc = await self.repo.get(job.document_id)
            if doc is not None and doc.status is not DocumentStatus.READY:
                doc.status = DocumentStatus.FAILED
        await self.uow.commit()
        if job.celery_task_id:
            self.dispatcher.revoke(job.celery_task_id)
        return job
