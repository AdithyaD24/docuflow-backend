"""Outbound email. Sending happens in the `default` Celery queue, never in the request."""

from __future__ import annotations

from typing import Protocol


class Mailer(Protocol):
    def send(self, *, to: str, subject: str, body: str) -> None: ...


class CeleryMailer:
    def send(self, *, to: str, subject: str, body: str) -> None:
        from app.worker.tasks.default import send_email  # noqa: PLC0415 — avoid import cycle

        send_email.delay(to=to, subject=subject, body=body)
