"""Redis pub/sub fan-out (spec §4: every gateway instance can deliver every event).

Each gateway process holds ONE pub/sub connection and multiplexes it across its sockets: a
channel is subscribed in Redis while at least one local socket listens to it. Messages are
already the versioned wire format (`{v, type, data}`), so they are forwarded byte for byte.

If the Redis connection breaks, events published meanwhile are lost. When the reader recovers
it tells every listener to `resync`, and clients refetch with `?since=` (spec §9).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import defaultdict
from typing import Any, Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.realtime.events import build_event

log = get_logger(__name__)
RETRY_SECONDS = 1.0


class Listener(Protocol):
    def deliver(self, message: str) -> None: ...


class Hub:
    def __init__(self, redis: Redis, *, poll_timeout: float = 1.0) -> None:
        self.redis = redis
        self.poll_timeout = poll_timeout
        self._pubsub: Any = None
        self._listeners: dict[str, set[Listener]] = defaultdict(set)
        self._lock = asyncio.Lock()
        self._reader: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def channels(self) -> set[str]:
        return {c for c, ls in self._listeners.items() if ls}

    async def subscribe(self, channel: str, listener: Listener) -> None:
        async with self._lock:
            listeners = self._listeners[channel]
            first = not listeners
            listeners.add(listener)
            if first:
                if self._pubsub is None:
                    self._pubsub = self.redis.pubsub(ignore_subscribe_messages=True)
                await self._pubsub.subscribe(channel)
            if self._reader is None or self._reader.done():
                self._reader = asyncio.create_task(self._read(), name="realtime-hub-reader")

    async def unsubscribe(self, channel: str, listener: Listener) -> None:
        async with self._lock:
            listeners = self._listeners.get(channel)
            if not listeners or listener not in listeners:
                return
            listeners.discard(listener)
            if not listeners:
                del self._listeners[channel]
                if self._pubsub is not None:
                    with contextlib.suppress(RedisError, OSError):
                        await self._pubsub.unsubscribe(channel)

    def _dispatch(self, channel: str, data: str) -> None:
        for listener in list(self._listeners.get(channel, ())):
            listener.deliver(data)

    async def _read(self) -> None:
        broken = False
        while not self._closed:
            try:
                if not self.channels:
                    await asyncio.sleep(self.poll_timeout)
                    continue
                msg = await self._pubsub.get_message(timeout=self.poll_timeout)
                if broken:
                    broken = False
                    await self._resubscribe()
                    self._broadcast_resync()
                if msg is None or msg.get("type") != "message":
                    continue
                channel, data = msg["channel"], msg["data"]
                if isinstance(channel, bytes):
                    channel = channel.decode()
                if isinstance(data, bytes):
                    data = data.decode()
                self._dispatch(str(channel), str(data))
            except asyncio.CancelledError:
                raise
            except (RedisError, OSError, RuntimeError) as exc:
                if not broken:
                    log.warning("realtime_pubsub_error", error=type(exc).__name__)
                broken = True
                await asyncio.sleep(RETRY_SECONDS)

    async def _resubscribe(self) -> None:
        channels = self.channels
        if channels and self._pubsub is not None:
            await self._pubsub.subscribe(*channels)

    def _broadcast_resync(self) -> None:
        message = build_event("resync", {"reason": "event_stream_interrupted"})
        seen: set[int] = set()
        for listeners in list(self._listeners.values()):
            for listener in list(listeners):
                if id(listener) not in seen:
                    seen.add(id(listener))
                    listener.deliver(message)

    async def close(self) -> None:
        self._closed = True
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
        if self._pubsub is not None:
            with contextlib.suppress(RedisError, OSError):
                await self._pubsub.aclose()
        self._listeners.clear()
