"""Realtime gateway: a separate process so long-lived sockets never starve API workers (spec §4).

`GET /ws?ticket=…` upgrades to a WebSocket. The ticket comes from `POST /api/v1/realtime/ticket`
(60 s, single use). After `ready`, clients join document rooms, send presence and receive every
event published to `doc:{id}`, `job:{id}` (when watched) and their own `user:{id}` channel.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, Response, WebSocket
from prometheus_client import Gauge
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.websockets import WebSocketDisconnect

from app import __version__
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.core.metrics import authorized, registry, render
from app.core.observability import init_sentry
from app.core.redis import close_redis, get_redis
from app.db.session import dispose_engines, get_async_sessionmaker
from app.realtime.access import DbAccess
from app.realtime.gateway import (
    CLOSE_INTERNAL,
    CLOSE_UNAUTHORIZED,
    Access,
    DisconnectedError,
    Gateway,
    GatewayConfig,
)
from app.realtime.hub import Hub
from app.realtime.presence import PresenceStore
from app.realtime.tickets import redeem_ticket

log = get_logger(__name__)
WS_CONNECTIONS = Gauge("docuflow_ws_connections", "Open realtime WebSocket connections")
CLOSE_POLICY = 1008
CLOSE_GOING_AWAY = 1001


class StarletteSocket:
    def __init__(self, websocket: WebSocket) -> None:
        self.ws = websocket

    async def receive_text(self) -> str:
        try:
            message = await self.ws.receive()
        except (WebSocketDisconnect, RuntimeError) as exc:
            raise DisconnectedError from exc
        if message["type"] == "websocket.disconnect":
            raise DisconnectedError
        text = message.get("text")
        if text is None:  # binary frames are not part of the protocol
            return (message.get("bytes") or b"").decode(errors="replace") or "\x00"
        return str(text)

    async def send_text(self, data: str) -> None:
        try:
            await self.ws.send_text(data)
        except (WebSocketDisconnect, RuntimeError) as exc:
            raise DisconnectedError from exc

    async def close(self, code: int, reason: str = "") -> None:
        await self.ws.close(code=code, reason=reason)


def create_realtime_app(
    settings: Settings | None = None,
    *,
    redis: Redis | None = None,
    access: Access | None = None,
    config: GatewayConfig | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_logs=settings.log_json)
    init_sentry(settings, component="realtime")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        r = redis or get_redis()
        hub = Hub(r)
        app.state.redis = r
        app.state.gateway = Gateway(
            redis=r,
            hub=hub,
            presence=PresenceStore(r),
            access=access or DbAccess(get_async_sessionmaker()),
            config=config,
        )
        try:
            yield
        finally:
            gateway: Gateway = app.state.gateway
            for session in list(gateway.sessions):
                with contextlib.suppress(Exception):
                    await session.socket.close(CLOSE_GOING_AWAY, "server restarting")
            await hub.close()
            if redis is None:
                await close_redis()
            if access is None:
                await dispose_engines()

    app = FastAPI(
        title=f"{settings.app_name} Realtime",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    allowed_origins = set(settings.cors_allow_origins)

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready() -> dict[str, str]:
        await app.state.redis.ping()
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    async def metrics(authorization: str | None = Header(default=None)) -> Response:
        token = settings.metrics_token
        if not authorized(authorization, token.get_secret_value() if token else None):
            return Response(status_code=404)
        body, content_type = render(registry())
        return Response(body, media_type=content_type)

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket, ticket: str | None = None) -> None:
        # CORS does not cover WebSockets: refuse other sites' pages (cross-site WS hijacking).
        origin = websocket.headers.get("origin")
        if origin is not None and origin not in allowed_origins:
            await websocket.close(code=CLOSE_POLICY)
            return
        gateway: Gateway = app.state.gateway
        try:
            user_id = await redeem_ticket(gateway.redis, ticket)
            identity = await gateway.access.identity(user_id) if user_id else None
        except (RedisError, OSError):
            await websocket.accept()
            await websocket.close(code=CLOSE_INTERNAL, reason="event stream unavailable")
            return
        await websocket.accept()
        if identity is None:
            # Accept first so the browser sees the code and fetches a new ticket.
            await websocket.close(code=CLOSE_UNAUTHORIZED, reason="invalid or expired ticket")
            return
        log.info("realtime_connected", user_id=str(identity.id))
        WS_CONNECTIONS.inc()
        try:
            await gateway.serve(StarletteSocket(websocket), identity)
        finally:
            WS_CONNECTIONS.dec()

    return app


app = create_realtime_app()
