"""Sentry bootstrap (SDK 3 sends no PII by default; keep it that way).

OpenTelemetry tracing + Prometheus metrics land in Phase 10 (spec §14)."""

from __future__ import annotations

from app.core.config import Settings


def init_sentry(settings: Settings, *, component: str) -> None:
    if not settings.sentry_dsn:
        return
    import sentry_sdk  # noqa: PLC0415 — only imported when configured

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.environment.value,
        traces_sample_rate=0.1 if settings.is_production else 1.0,
        server_name=component,
    )
