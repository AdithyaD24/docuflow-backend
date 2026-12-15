"""FastAPI application factory for the stateless REST API process (spec §4)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api import health, metrics
from app.api.v1.router import api_router
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging, get_logger
from app.core.metrics import MetricsMiddleware
from app.core.middleware import RequestContextMiddleware, SecurityHeadersMiddleware
from app.core.observability import init_sentry, init_tracing
from app.core.redis import close_redis
from app.db.session import dispose_engines


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    get_logger(__name__).info("startup", version=__version__)
    yield
    await close_redis()
    await dispose_engines()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_logs=settings.log_json)
    init_sentry(settings, component="api")

    app = FastAPI(
        title=f"{settings.app_name} API",
        version=__version__,
        debug=settings.debug,
        openapi_url=f"{settings.api_v1_prefix}/openapi.json",
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        lifespan=lifespan,
    )

    # Middleware runs outermost-last-added: request context wraps everything.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allow_origins,
        allow_credentials=True,  # refresh-token cookie
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "If-Match",
            "Idempotency-Key",
            "X-Request-ID",
            "X-CSRF-Token",
        ],
        expose_headers=["ETag", "X-Request-ID", "Location"],
    )
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.is_production)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(MetricsMiddleware, skip=("/metrics", "/health/live", "/health/ready"))

    register_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(metrics.router)
    app.include_router(api_router, prefix=settings.api_v1_prefix)
    init_tracing(settings, component="api", app=app)
    return app


app = create_app()
