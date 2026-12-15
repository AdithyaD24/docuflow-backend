"""AI features (spec §10, Phase 9): summaries, extraction, redaction suggestions, chat.

The API never calls a model. It checks permissions, the feature flag, the document's state
and the caller's monthly quota, then queues work on the `ai` queue: a job (summary,
extraction, redaction suggestions) or one chat question whose answer the worker streams
through Redis (backend D-068).

Summaries, extractions and suggestions are cached per document version + prompt version +
request (spec §10): an identical request reuses the existing job (and costs no tokens), and
any reader of the document can reuse it, since the result only restates the document.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.ai import prompts
from app.core.ai_quota import AIQuota
from app.core.config import Settings
from app.core.errors import (
    ConflictError,
    NotFoundError,
    RateLimitedError,
    ServiceUnavailableError,
)
from app.db.uuid7 import uuid7
from app.models import AIConversation, AIMessage, Document, ProcessingJob, User
from app.models.enums import AIMessageRole, DocumentStatus, JobStatus, JobType
from app.permissions import Action, authorize, can
from app.permissions.resolver import load_document_grants
from app.repositories.ai import AIRepository
from app.repositories.documents import DocumentRepository
from app.repositories.sql import SqlUnitOfWork
from app.services.gateways import JobDispatcher

# A question still unanswered after this long is treated as lost (worker crash).
ANSWER_GRACE = timedelta(minutes=5)
TITLE_CHARS = 80


def _now() -> datetime:
    return datetime.now(UTC)


def _cache_key(version_id: uuid.UUID, prompt_version: str, request: dict[str, Any]) -> str:
    body = json.dumps(request, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{version_id}|{prompt_version}|{body}".encode()).hexdigest()
    return digest[:32]


class AIService:
    def __init__(
        self,
        *,
        settings: Settings,
        ai: AIRepository,
        documents: DocumentRepository,
        uow: SqlUnitOfWork,
        dispatcher: JobDispatcher,
        quota: AIQuota,
    ) -> None:
        self.settings = settings
        self.ai = ai
        self.documents = documents
        self.uow = uow
        self.dispatcher = dispatcher
        self.quota = quota

    # ------------------------------------------------------------ guards

    def _require_enabled(self) -> None:
        if not self.settings.ai_available:
            raise ServiceUnavailableError("AI features are turned off", code="ai_disabled")

    async def _document(self, actor: User, document_id: uuid.UUID, *actions: Action) -> Document:
        grants = await load_document_grants(
            self.ai.session, user_id=actor.id, document_id=document_id
        )
        for action in actions:
            authorize(grants, action, resource="document")
        doc = await self.documents.get(document_id)
        if doc is None or doc.deleted_at is not None:
            raise NotFoundError("Document not found", code="document_not_found")
        return doc

    @staticmethod
    def _ready(doc: Document) -> uuid.UUID:
        if doc.status is not DocumentStatus.READY or doc.current_version_id is None:
            raise ConflictError("The document is not ready yet", code="document_not_ready")
        if doc.is_scanned:
            # Spec §10: AI waits for OCR text.
            raise ConflictError(
                "This is a scanned document. Run text recognition (OCR) first.",
                code="document_needs_ocr",
            )
        return doc.current_version_id

    async def _check_quota(self, actor: User, doc: Document) -> None:
        state = await self.quota.state(actor.id, doc.workspace_id)
        if state.exceeded:
            raise RateLimitedError(
                "The monthly AI allowance is used up. It resets at the start of next month.",
                code="ai_quota_exceeded",
            )

    # ------------------------------------------------------------ status

    async def status(self, actor: User) -> dict[str, Any]:
        enabled = self.settings.ai_available
        return {
            "enabled": enabled,
            "model": self.settings.ai_chat_model if enabled else None,
            "embeddings": enabled and self.settings.embeddings_available,
            "tokens_used": await self.quota.user_used(actor.id) if enabled else 0,
            "tokens_limit": self.settings.ai_monthly_tokens_per_user,
        }

    # ------------------------------------------------------------ jobs

    async def _job(
        self,
        actor: User,
        doc: Document,
        job_type: JobType,
        *,
        prompt_version: str,
        request: dict[str, Any],
        ip: str | None,
    ) -> tuple[ProcessingJob, bool]:
        version_id = self._ready(doc)
        key = _cache_key(version_id, prompt_version, {"type": job_type.value, **request})
        if (cached := await self.ai.cached_job(doc.id, job_type, key)) is not None:
            return cached, True
        await self._check_quota(actor, doc)
        job = ProcessingJob(
            id=uuid7(),
            document_id=doc.id,
            user_id=actor.id,
            job_type=job_type,
            status=JobStatus.QUEUED,
            progress=0,
            params={**request, "version_id": str(version_id), "cache_key": key},
            attempts=0,
        )
        await self.ai.add(job)
        await self.documents.log(
            action=f"ai.{job_type.value}",
            actor_id=actor.id,
            workspace_id=doc.workspace_id,
            document_id=doc.id,
            ip=ip,
            metadata={"job_id": str(job.id)},
        )
        await self.uow.commit()
        job.celery_task_id = self.dispatcher.enqueue_ai(job.id)
        await self.uow.commit()
        return job, False

    async def summary(
        self, actor: User, document_id: uuid.UUID, *, length: str, ip: str | None
    ) -> tuple[ProcessingJob, bool]:
        doc = await self._document(actor, document_id, Action.DOCUMENT_READ)
        self._require_enabled()
        return await self._job(
            actor,
            doc,
            JobType.AI_SUMMARIZE,
            prompt_version=prompts.SUMMARY_VERSION,
            request={"length": length},
            ip=ip,
        )

    async def extract(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        fields: list[tuple[str, str]],
        ip: str | None,
    ) -> tuple[ProcessingJob, bool]:
        doc = await self._document(actor, document_id, Action.DOCUMENT_READ)
        self._require_enabled()
        return await self._job(
            actor,
            doc,
            JobType.AI_EXTRACT,
            prompt_version=prompts.EXTRACT_VERSION,
            request={"fields": [{"field": n.strip(), "description": d} for n, d in fields]},
            ip=ip,
        )

    async def redaction_suggestions(
        self, actor: User, document_id: uuid.UUID, *, ip: str | None
    ) -> tuple[ProcessingJob, bool]:
        # Suggestions lead to redactions, so they need the redact permission (editor+).
        doc = await self._document(actor, document_id, Action.DOCUMENT_READ, Action.DOCUMENT_REDACT)
        self._require_enabled()
        return await self._job(
            actor,
            doc,
            JobType.AI_REDACTION,
            prompt_version=prompts.PII_VERSION,
            request={},
            ip=ip,
        )

    # ------------------------------------------------------------ conversations

    async def _conversation(self, actor: User, conversation_id: uuid.UUID) -> AIConversation:
        conv = await self.ai.conversation(conversation_id)
        if conv is None or conv.user_id != actor.id:
            raise NotFoundError("Conversation not found", code="ai_conversation_not_found")
        grants = await load_document_grants(
            self.ai.session, user_id=actor.id, document_id=conv.document_id
        )
        doc = await self.documents.get(conv.document_id)
        if not can(grants, Action.DOCUMENT_READ) or doc is None or doc.deleted_at is not None:
            # Access was lost since the chat started: the chat goes with it.
            raise NotFoundError("Conversation not found", code="ai_conversation_not_found")
        return conv

    async def start_conversation(
        self, actor: User, document_id: uuid.UUID, *, title: str | None
    ) -> AIConversation:
        doc = await self._document(actor, document_id, Action.DOCUMENT_READ)
        self._require_enabled()
        conv = AIConversation(id=uuid7(), document_id=doc.id, user_id=actor.id, title=title)
        await self.ai.add(conv)
        await self.uow.commit()
        return conv

    async def conversations(
        self, actor: User, document_id: uuid.UUID, *, limit: int
    ) -> list[AIConversation]:
        doc = await self._document(actor, document_id, Action.DOCUMENT_READ)
        return await self.ai.conversations(doc.id, actor.id, limit=limit)

    async def messages(self, actor: User, conversation_id: uuid.UUID) -> list[AIMessage]:
        conv = await self._conversation(actor, conversation_id)
        return await self.ai.messages(conv.id)

    async def delete_conversation(self, actor: User, conversation_id: uuid.UUID) -> None:
        conv = await self._conversation(actor, conversation_id)
        await self.ai.delete_conversation(conv.id)
        await self.uow.commit()

    async def ask(self, actor: User, conversation_id: uuid.UUID, *, content: str) -> AIMessage:
        """Stores the question and queues its answer; the caller streams the answer."""
        conv = await self._conversation(actor, conversation_id)
        self._require_enabled()
        doc = await self._document(actor, conv.document_id, Action.DOCUMENT_READ)
        self._ready(doc)
        last = await self.ai.last_message(conv.id)
        if (
            last is not None
            and last.role is AIMessageRole.USER
            and _now() - last.created_at < ANSWER_GRACE
        ):
            raise ConflictError(
                "The previous question is still being answered", code="ai_answer_in_progress"
            )
        await self._check_quota(actor, doc)
        question = AIMessage(
            id=uuid7(),
            conversation_id=conv.id,
            role=AIMessageRole.USER,
            content=content,
            citations=[],
        )
        await self.ai.add(question)
        if not conv.title:
            conv.title = content[:TITLE_CHARS]
        conv.updated_at = _now()
        # Not in the document's activity feed: collaborators don't see who asked what.
        await self.uow.commit()
        self.dispatcher.enqueue_question(question.id)
        return question
