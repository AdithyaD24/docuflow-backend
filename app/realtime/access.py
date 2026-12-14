"""Database-backed permission checks for the gateway: the same `permissions.can` policy as the
REST API, with a short-lived session per check (sockets live for hours; sessions must not)."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import ProcessingJob, User
from app.permissions import Action, can
from app.permissions.resolver import load_document_grants
from app.realtime.gateway import Identity


class DbAccess:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def identity(self, user_id: uuid.UUID) -> Identity | None:
        async with self.sessions() as s:
            user = await s.get(User, user_id)
            if user is None or not user.is_active:
                return None
            return Identity(id=user.id, name=user.name)

    async def can_read_document(self, user_id: uuid.UUID, document_id: uuid.UUID) -> bool:
        async with self.sessions() as s:
            grants = await load_document_grants(s, user_id=user_id, document_id=document_id)
            return can(grants, Action.DOCUMENT_READ)

    async def can_watch_job(self, user_id: uuid.UUID, job_id: uuid.UUID) -> bool:
        """Mirrors `JobService._visible`: the job's owner, or anyone who can read its document."""
        async with self.sessions() as s:
            job = await s.get(ProcessingJob, job_id)
            if job is None:
                return False
            if job.user_id == user_id:
                return True
            if job.document_id is None:
                return False
            grants = await load_document_grants(s, user_id=user_id, document_id=job.document_id)
            return can(grants, Action.DOCUMENT_READ)
