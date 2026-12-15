from __future__ import annotations

import smtplib

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.worker.celery_app import BaseTask, Queues, celery_app
from app.worker.errors import TransientError
from app.worker.tasks.default import open_smtp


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


def test_smtp_security_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, **_: object) -> None:
            calls.append(f"connect {host}:{port}")

        def starttls(self, **_: object) -> None:
            calls.append("starttls")

        def login(self, user: str, password: str) -> None:
            calls.append(f"login {user}:{password}")

    class FakeSSL(FakeSMTP):
        def __init__(self, host: str, port: int, **kw: object) -> None:
            calls.append("ssl")
            super().__init__(host, port, **kw)

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSSL)

    open_smtp(Settings(smtp_host="mailpit", smtp_port=1025))
    assert calls == ["connect mailpit:1025"]
    calls.clear()
    open_smtp(
        Settings(
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_security="starttls",
            smtp_username="apikey",
            smtp_password=SecretStr("pw"),
        )
    )
    assert calls == ["connect smtp.example.com:587", "starttls", "login apikey:pw"]
    calls.clear()
    open_smtp(Settings(smtp_host="smtp.example.com", smtp_port=465, smtp_security="ssl"))
    assert calls == ["ssl", "connect smtp.example.com:465"]
