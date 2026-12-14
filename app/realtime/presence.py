"""Who is looking at a document (spec §9: not persisted, a Redis hash with a TTL).

One hash per document, `presence:doc:{id}`, one field per connection. Every entry carries the
time it was last refreshed; the gateway refreshes its entries on each heartbeat, so entries left
behind by a crashed gateway instance age out after `STALE_SECONDS` and are pruned on read.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from redis.asyncio import Redis

STALE_SECONDS = 75  # three missed 25 s heartbeats
KEY_TTL_SECONDS = 120


def presence_key(document_id: uuid.UUID) -> str:
    return f"presence:doc:{document_id}"


class PresenceStore:
    def __init__(self, redis: Redis, *, clock: Any = time.time) -> None:
        self.redis = redis
        self.clock = clock

    async def put(self, document_id: uuid.UUID, entry: dict[str, Any]) -> None:
        key = presence_key(document_id)
        value = json.dumps({**entry, "at": self.clock()})
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.hset(key, entry["connection_id"], value)
            pipe.expire(key, KEY_TTL_SECONDS)
            await pipe.execute()

    async def remove(self, document_id: uuid.UUID, connection_id: str) -> None:
        await self.redis.hdel(presence_key(document_id), connection_id)

    async def members(self, document_id: uuid.UUID) -> list[dict[str, Any]]:
        key = presence_key(document_id)
        raw: dict[Any, Any] = await self.redis.hgetall(key)
        cutoff = self.clock() - STALE_SECONDS
        alive: list[dict[str, Any]] = []
        stale: list[Any] = []
        for field, value in raw.items():
            try:
                entry = json.loads(value)
            except ValueError:
                stale.append(field)
                continue
            if not isinstance(entry, dict) or float(entry.get("at", 0)) < cutoff:
                stale.append(field)
                continue
            entry.pop("at", None)
            alive.append(entry)
        if stale:
            await self.redis.hdel(key, *stale)
        alive.sort(key=lambda e: str(e.get("connection_id")))
        return alive
