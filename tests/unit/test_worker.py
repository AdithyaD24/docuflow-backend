from __future__ import annotations

from app.worker.celery_app import BaseTask, Queues, celery_app
from app.worker.errors import TransientError


def test_all_spec_queues_declared() -> None:
    declared = {q.name for q in celery_app.conf.task_queues}
    assert declared == {"ingest", "pdf_ops", "ocr", "ai", "default"}


def test_routing_by_module() -> None:
    router = celery_app.amqp.router
    for q in Queues.ALL:
        route = router.route({}, f"app.worker.tasks.{q}.anything")
        assert route["queue"].name == q


def test_reliability_defaults() -> None:
    assert BaseTask.acks_late is True
    assert BaseTask.reject_on_worker_lost is True
    assert BaseTask.autoretry_for == (TransientError,)
    assert BaseTask.max_retries == 5
    assert celery_app.conf.worker_prefetch_multiplier == 1


def test_ping_runs_eagerly() -> None:
    from app.worker.tasks.default import ping  # noqa: PLC0415

    assert ping.delay().get(timeout=1) == "pong"
