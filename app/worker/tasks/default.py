"""`default` queue: email, notifications, cleanup (Beat schedules)."""

from __future__ import annotations

import smtplib
import ssl

from app.core.config import Settings
from app.worker.celery_app import celery_app


@celery_app.task(name="app.worker.tasks.default.ping")
def ping() -> str:
    """Smoke test for broker + worker wiring: `celery -A app.worker call …default.ping`."""
    return "pong"


def open_smtp(s: Settings) -> smtplib.SMTP:
    """An SMTP connection per `SMTP_SECURITY`, logged in when `SMTP_USERNAME` is set.
    TLS always verifies the server certificate."""
    context = ssl.create_default_context()
    smtp: smtplib.SMTP
    if s.smtp_security == "ssl":
        smtp = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=10, context=context)
    else:
        smtp = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=10)
        if s.smtp_security == "starttls":
            smtp.starttls(context=context)
    if s.smtp_username:
        password = s.smtp_password.get_secret_value() if s.smtp_password else ""
        smtp.login(s.smtp_username, password)
    return smtp


@celery_app.task(name="app.worker.tasks.default.send_email")
def send_email(*, to: str, subject: str, body: str) -> None:
    """Plain-text email over SMTP (Mailpit locally, SES in prod). The body may contain
    one-time links, so it is never logged."""
    from email.message import EmailMessage  # noqa: PLC0415

    from app.core.config import get_settings  # noqa: PLC0415
    from app.worker.errors import TransientError  # noqa: PLC0415

    s = get_settings()
    msg = EmailMessage()
    msg["From"] = s.smtp_from
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        with open_smtp(s) as smtp:
            smtp.send_message(msg)
    except (OSError, smtplib.SMTPException) as exc:
        raise TransientError("smtp send failed") from exc


@celery_app.task(name="app.worker.tasks.default.purge_trash")
def purge_trash() -> int:
    from app.core.config import get_settings  # noqa: PLC0415
    from app.worker import maintenance  # noqa: PLC0415

    return maintenance.purge_trash(get_settings())


@celery_app.task(name="app.worker.tasks.default.clean_orphan_uploads")
def clean_orphan_uploads() -> int:
    from app.core.config import get_settings  # noqa: PLC0415
    from app.worker import maintenance  # noqa: PLC0415

    return maintenance.clean_orphan_uploads(get_settings())


@celery_app.task(name="app.worker.tasks.default.reconcile_stuck_jobs")
def reconcile_stuck_jobs() -> int:
    from app.core.config import get_settings  # noqa: PLC0415
    from app.worker import maintenance  # noqa: PLC0415

    return maintenance.reconcile_stuck_jobs(get_settings())
