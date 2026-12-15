"""`ai` queue: summaries, extraction, redaction suggestions and chat answers (spec §10).

Rate-limited at the queue (`rate_limit` per worker) on top of the API's per-user limits and
monthly quotas. Provider 429/5xx errors retry with backoff for jobs; a chat answer doesn't
retry (the person is waiting) and reports the error on its stream instead.
"""

from __future__ import annotations

import uuid

from celery import Task

from app.ai.guardrails import record_usage
from app.ai.providers import embedding_provider, llm_provider
from app.ai.streams import RedisChatSink
from app.core.config import get_settings
from app.db.session import sync_session
from app.realtime.events import publish
from app.worker.celery_app import celery_app
from app.worker.pipelines.ai import AiDeps, AiJobRun, ChatRun
from app.worker.tasks.ingest import S3WorkerStorage, _is_transient


def default_deps() -> AiDeps:
    settings = get_settings()
    return AiDeps(
        settings=settings,
        session=sync_session,
        storage=S3WorkerStorage(),
        publish=publish,
        llm=lambda: llm_provider(settings),
        embedder=lambda: embedding_provider(settings),
        record_usage=record_usage,
        chat=RedisChatSink(),
    )


@celery_app.task(
    bind=True,
    name="app.worker.tasks.ai.run_ai_job",
    soft_time_limit=600,
    time_limit=720,
    rate_limit="30/m",
    autoretry_for=(),
)
def run_ai_job(self: Task, job_id: str) -> None:  # type: ignore[type-arg]
    run = AiJobRun(uuid.UUID(job_id), default_deps())
    try:
        run.run()
    except Exception as exc:
        if _is_transient(exc) and self.request.retries < (self.max_retries or 0):
            raise self.retry(exc=exc, countdown=min(300, 2 ** (self.request.retries + 3))) from exc
        run.fail_unexpectedly("The AI request failed; please try again")
        raise


@celery_app.task(
    bind=True,
    name="app.worker.tasks.ai.answer_question",
    soft_time_limit=240,
    time_limit=300,
    acks_late=False,  # never answer the same question twice after a worker crash
    autoretry_for=(),
    max_retries=0,
)
def answer_question(self: Task, message_id: str) -> None:  # type: ignore[type-arg]
    run = ChatRun(uuid.UUID(message_id), default_deps())
    try:
        run.run()
    except Exception:
        run.fail_unexpectedly()
        raise
