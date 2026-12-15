"""Conversations, messages and cached AI job results (Phase 9)."""

from __future__ import annotations

import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AIConversation, AIMessage, ProcessingJob
from app.models.enums import JobStatus, JobType

LIVE = (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.SUCCEEDED)


class AIRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, obj: AIConversation | AIMessage | ProcessingJob) -> None:
        self.session.add(obj)
        await self.session.flush()

    async def conversation(self, conversation_id: uuid.UUID) -> AIConversation | None:
        return await self.session.get(AIConversation, conversation_id)

    async def conversations(
        self, document_id: uuid.UUID, user_id: uuid.UUID, *, limit: int
    ) -> list[AIConversation]:
        rows = await self.session.scalars(
            select(AIConversation)
            .where(AIConversation.document_id == document_id, AIConversation.user_id == user_id)
            .order_by(AIConversation.updated_at.desc(), AIConversation.id.desc())
            .limit(limit)
        )
        return list(rows)

    async def messages(self, conversation_id: uuid.UUID) -> list[AIMessage]:
        rows = await self.session.scalars(
            select(AIMessage)
            .where(AIMessage.conversation_id == conversation_id)
            .order_by(AIMessage.id)
        )
        return list(rows)

    async def last_message(self, conversation_id: uuid.UUID) -> AIMessage | None:
        result: AIMessage | None = await self.session.scalar(
            select(AIMessage)
            .where(AIMessage.conversation_id == conversation_id)
            .order_by(AIMessage.id.desc())
            .limit(1)
        )
        return result

    async def delete_conversation(self, conversation_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(AIConversation).where(AIConversation.id == conversation_id)
        )

    async def cached_job(
        self, document_id: uuid.UUID, job_type: JobType, cache_key: str
    ) -> ProcessingJob | None:
        """A queued, running or finished job for the same version + prompt + request."""
        result: ProcessingJob | None = await self.session.scalar(
            select(ProcessingJob)
            .where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == job_type,
                ProcessingJob.status.in_(LIVE),
                ProcessingJob.params["cache_key"].astext == cache_key,
            )
            .order_by(ProcessingJob.created_at.desc())
            .limit(1)
        )
        return result
