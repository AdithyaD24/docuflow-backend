"""Short-lived secrets a job needs but the database must never hold (export passwords).

The API puts the value in Redis under the job id with a TTL; the worker reads it and deletes it
when the job settles (backend D-058). A job that runs after the TTL fails cleanly.
"""

from __future__ import annotations

import uuid

from redis import Redis

from app.core.config import get_settings
from app.core.redis import get_redis


def _key(job_id: uuid.UUID, name: str) -> str:
    return f"job-secret:{job_id}:{name}"


async def put(job_id: uuid.UUID, name: str, value: str, *, ttl_seconds: int) -> None:
    await get_redis().set(_key(job_id, name), value, ex=ttl_seconds)


def _sync() -> Redis:
    return Redis.from_url(str(get_settings().redis_url), socket_connect_timeout=3)


def read(job_id: uuid.UUID, name: str) -> str | None:
    raw = _sync().get(_key(job_id, name))
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


def forget(job_id: uuid.UUID, name: str) -> None:
    _sync().delete(_key(job_id, name))
