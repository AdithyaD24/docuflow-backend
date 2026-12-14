"""Publishing realtime events to Redis pub/sub (spec §9). The gateway (`app.realtime.gateway`)
subscribes to `doc:{id}`, `job:{id}` and `user:{id}` and fans out to sockets. Messages are
versioned JSON."""

from __future__ import annotations

import json
import uuid
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from redis import Redis
from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.logging import get_logger

if TYPE_CHECKING:
    from app.models import Notification

log = get_logger(__name__)
EVENT_VERSION = 1


def doc_channel(document_id: uuid.UUID) -> str:
    return f"doc:{document_id}"


def job_channel(job_id: uuid.UUID) -> str:
    return f"job:{job_id}"


def user_channel(user_id: uuid.UUID) -> str:
    return f"user:{user_id}"


def notification_event(note: Notification) -> dict[str, Any]:
    """`notification.new` data: the same shape as a `GET /notifications` item."""
    return {
        "id": str(note.id),
        "type": note.type,
        "payload": note.payload,
        "read_at": None,
        "created_at": note.created_at.isoformat(),
    }


def build_event(event_type: str, payload: dict[str, Any]) -> str:
    return json.dumps({"v": EVENT_VERSION, "type": event_type, "data": payload}, default=str)


@lru_cache
def _sync_redis() -> Redis:
    return Redis.from_url(str(get_settings().redis_url), socket_connect_timeout=3)


def publish(channels: list[str], event_type: str, payload: dict[str, Any]) -> None:
    """Best effort from workers: the DB is the source of truth and clients resync on reconnect,
    so a lost event must never fail a job."""
    message = build_event(event_type, payload)
    try:
        redis = _sync_redis()
        for channel in channels:
            redis.publish(channel, message)
    except RedisError:
        log.warning("event_publish_failed", event_type=event_type)
