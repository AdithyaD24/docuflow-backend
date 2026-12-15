"""Error reporting and tracing (spec §14).

- Sentry: SDK 3 sends no PII by default; keep it that way.
- OpenTelemetry: on when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Spans go to an OTLP/HTTP
  collector (Tempo, Jaeger, X-Ray via ADOT...). FastAPI requests and Celery tasks are
  instrumented; the Celery instrumentation puts the trace context in task headers, so a
  request and the job it queued share one trace. Log lines carry `trace_id`
  (`app.core.logging.add_trace_id`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app import __version__
from app.core.config import Settings
from app.core.logging import get_logger

if TYPE_CHECKING:
    from fastapi import FastAPI

log = get_logger(__name__)
_tracing_ready = False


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


def init_tracing(settings: Settings, *, component: str, app: FastAPI | None = None) -> bool:
    """Set up the OTLP exporter once per process; instrument `app` and Celery. False if off."""
    global _tracing_ready  # noqa: PLW0603 — process-wide, like the SDK's own provider
    if not settings.otel_exporter_otlp_endpoint:
        return False
    # Imported lazily: deployments without a collector don't pay for the SDK at startup.
    from opentelemetry import trace  # noqa: PLC0415
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # noqa: PLC0415
        OTLPSpanExporter,
    )
    from opentelemetry.instrumentation.celery import CeleryInstrumentor  # noqa: PLC0415
    from opentelemetry.sdk.resources import Resource  # noqa: PLC0415
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
    from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: PLC0415
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased  # noqa: PLC0415

    if not _tracing_ready:
        provider = TracerProvider(
            resource=Resource.create(
                {
                    "service.name": f"docuflow-{component}",
                    "service.version": __version__,
                    "deployment.environment": settings.environment.value,
                }
            ),
            sampler=ParentBased(TraceIdRatioBased(settings.otel_sample_ratio)),
        )
        endpoint = settings.otel_exporter_otlp_endpoint.rstrip("/") + "/v1/traces"
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        trace.set_tracer_provider(provider)
        CeleryInstrumentor().instrument()  # type: ignore[no-untyped-call]
        _tracing_ready = True
        log.info("tracing_enabled", component=component)
    if app is not None:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor  # noqa: PLC0415

        # Health and metrics probes would drown real traffic.
        FastAPIInstrumentor.instrument_app(app, excluded_urls="health/.*,metrics")
    return True
