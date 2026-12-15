"""`GET /metrics`: Prometheus scrape endpoint (spec §14). Mounted at the root, like health.

Closed unless `METRICS_TOKEN` is set; then it needs `Authorization: Bearer <token>` (D-070).
Unknown and unauthorized callers both get 404, so the endpoint's existence isn't revealed.
"""

from __future__ import annotations

from functools import lru_cache

import anyio
from fastapi import APIRouter, Header, Response
from redis import Redis

from app.core.config import get_settings
from app.core.metrics import RedisCollector, authorized, registry, render
from app.worker.celery_app import Queues

router = APIRouter(tags=["ops"], include_in_schema=False)


@lru_cache(maxsize=1)
def _collector() -> RedisCollector:
    s = get_settings()
    connect = {"socket_connect_timeout": 2, "socket_timeout": 2}
    return RedisCollector(
        stats=Redis.from_url(str(s.redis_url), **connect),
        broker=Redis.from_url(s.celery_broker_url, **connect),
        queues=Queues.ALL,
    )


def _scrape() -> tuple[bytes, str]:
    return render(registry([_collector()]))


@router.get("/metrics")
async def metrics(authorization: str | None = Header(default=None)) -> Response:
    token = get_settings().metrics_token
    if not authorized(authorization, token.get_secret_value() if token else None):
        return Response(status_code=404)
    body, content_type = await anyio.to_thread.run_sync(_scrape)
    return Response(body, media_type=content_type)
