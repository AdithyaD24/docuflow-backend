"""Chat answers stream worker → API through a Redis Stream per question (backend D-068).

The LLM call runs in the `ai` worker (never in the request path). The worker appends events
to `ai:chat:<message id>`; the API's SSE response reads them from the start, so it doesn't
matter whether the worker or the reader starts first. Streams expire after 10 minutes.

Events: `status` {state}, `delta` {text}, `done` {message}, `error` {code, detail}.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Protocol

from redis import Redis
from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)

STREAM_TTL_SECONDS = 600
MAX_EVENTS = 5000


def stream_key(message_id: uuid.UUID | str) -> str:
    return f"ai:chat:{message_id}"


class ChatSink(Protocol):
    def emit(self, message_id: uuid.UUID, event: str, data: dict[str, Any]) -> None: ...


class RedisChatSink:
    def __init__(self, redis: Redis | None = None) -> None:
        self.redis = redis or Redis.from_url(
            str(get_settings().redis_url), socket_connect_timeout=3
        )

    def emit(self, message_id: uuid.UUID, event: str, data: dict[str, Any]) -> None:
        key = stream_key(message_id)
        try:
            with self.redis.pipeline(transaction=False) as pipe:
                pipe.xadd(
                    key,
                    {"event": event, "data": json.dumps(data, default=str)},
                    maxlen=MAX_EVENTS,
                    approximate=True,
                )
                pipe.expire(key, STREAM_TTL_SECONDS)
                pipe.execute()
        except RedisError:
            # The answer is still stored in ai_messages; the client refetches on error/timeout.
            log.warning("ai_stream_emit_failed", kind=event)
