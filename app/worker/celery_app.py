"""Celery application (spec §8).

Run one process per queue in prod, e.g. `celery -A app.worker worker -Q ingest`.
Locally a single worker consumes every queue (see docker-compose.yml).
"""

from __future__ import annotations

import time
from typing import Any

from celery import Celery, Task
from celery.schedules import crontab
from celery.signals import setup_logging, task_postrun, task_prerun, worker_process_init
from kombu import Queue

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.metrics import WorkerStats
from app.core.observability import init_sentry, init_tracing
from app.worker.errors import TransientError


class Queues:
    INGEST = "ingest"
    PDF_OPS = "pdf_ops"
    OCR = "ocr"
    AI = "ai"
    DEFAULT = "default"

    ALL = (INGEST, PDF_OPS, OCR, AI, DEFAULT)


# Tasks live in app/worker/tasks/<queue>.py and are routed by module.
TASK_ROUTES: dict[str, dict[str, str]] = {
    f"app.worker.tasks.{q}.*": {"queue": q} for q in Queues.ALL
}


BEAT_SCHEDULE: dict[str, dict[str, Any]] = {
    "purge-trash": {
        "task": "app.worker.tasks.default.purge_trash",
        "schedule": crontab(minute="17", hour="3"),
    },
    "clean-orphan-uploads": {
        "task": "app.worker.tasks.default.clean_orphan_uploads",
        "schedule": crontab(minute="23"),
    },
    "reconcile-stuck-jobs": {
        "task": "app.worker.tasks.default.reconcile_stuck_jobs",
        "schedule": crontab(minute="*/10"),
    },
}


class BaseTask(Task):  # type: ignore[type-arg]
    """Reliability defaults for every task (spec §8)."""

    acks_late = True
    reject_on_worker_lost = True
    autoretry_for = (TransientError,)
    retry_backoff = True
    retry_backoff_max = 600
    retry_jitter = True
    max_retries = 5


def create_celery() -> Celery[BaseTask]:
    s = get_settings()
    celery = Celery("docuflow", task_cls=BaseTask)
    celery.conf.update(
        broker_url=s.celery_broker_url,
        result_backend=s.celery_result_backend,
        task_queues=[Queue(q) for q in Queues.ALL],
        task_default_queue=Queues.DEFAULT,
        task_routes=TASK_ROUTES,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        task_track_started=True,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,  # long tasks: don't hoard work
        worker_max_tasks_per_child=200,  # bound memory growth from PDF libs
        task_soft_time_limit=300,
        task_time_limit=360,
        result_expires=3600,
        broker_transport_options={"visibility_timeout": 3600},
        broker_connection_retry_on_startup=True,
        task_always_eager=s.celery_task_always_eager,
        task_eager_propagates=True,
        timezone="UTC",
        enable_utc=True,
        beat_schedule=BEAT_SCHEDULE,
        imports=[f"app.worker.tasks.{q}" for q in Queues.ALL],
    )
    return celery


@setup_logging.connect
def _setup_logging(**_: Any) -> None:
    s = get_settings()
    configure_logging(s.log_level, json_logs=s.log_json)


@worker_process_init.connect
def _init_worker(**_: Any) -> None:
    init_sentry(get_settings(), component="worker")
    init_tracing(get_settings(), component="worker")


# Task timing for /metrics (spec §14): started-at per task id, written to Redis on finish.
_started: dict[str, float] = {}
_stats: WorkerStats | None = None


@task_prerun.connect
def _task_started(task_id: str | None = None, **_: Any) -> None:
    if task_id:
        _started[task_id] = time.monotonic()


@task_postrun.connect
def _task_finished(
    task_id: str | None = None, task: Any = None, state: str | None = None, **_: Any
) -> None:
    global _stats  # noqa: PLW0603 — one Redis client per worker process
    started = _started.pop(task_id, None) if task_id else None
    if started is None or get_settings().celery_task_always_eager:
        return
    if _stats is None:
        _stats = WorkerStats.from_url(str(get_settings().redis_url))
    name = str(getattr(task, "name", "unknown"))
    _stats.record_task(name, state or "UNKNOWN", time.monotonic() - started)


celery_app = create_celery()
