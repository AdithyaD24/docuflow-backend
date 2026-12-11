"""`default` queue: email, notifications, cleanup (Beat schedules)."""

from __future__ import annotations

from app.worker.celery_app import celery_app


@celery_app.task(name="app.worker.tasks.default.ping")
def ping() -> str:
    """Smoke test for broker + worker wiring: `celery -A app.worker call …default.ping`."""
    return "pong"


@celery_app.task(name="app.worker.tasks.default.send_email")
def send_email(*, to: str, subject: str, body: str) -> None:
    """Plain-text email over SMTP (Mailpit locally, SES in prod). The body may contain
    one-time links, so it is never logged."""
    import smtplib  # noqa: PLC0415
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
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=10) as smtp:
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
