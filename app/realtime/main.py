"""Realtime gateway: a separate process so long-lived sockets never starve API workers (spec §4).

Phase 0 ships only the process + health probe. Phase 5 adds `/ws?ticket=…`, room joins with
permission checks, presence in Redis hashes and `doc:{id}` / `user:{id}` pub/sub fan-out.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, status

from app import __version__
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.observability import init_sentry
from app.core.redis import close_redis, get_redis


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield
    await close_redis()


def create_realtime_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level, json_logs=settings.log_json)
    init_sentry(settings, component="realtime")
    app = FastAPI(
        title=f"{settings.app_name} Realtime",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready() -> dict[str, str]:
        await get_redis().ping()
        return {"status": "ok"}

    @app.websocket("/ws")
    async def ws_placeholder(websocket: WebSocket) -> None:
        # 1013 "try again later" until Phase 5 implements ticket auth + rooms.
        await websocket.close(code=status.WS_1013_TRY_AGAIN_LATER)

    return app


app = create_realtime_app()
