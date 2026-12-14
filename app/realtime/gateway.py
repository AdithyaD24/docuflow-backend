"""One WebSocket connection's lifecycle (spec §9), independent of the web framework.

`serve()` runs four things at once and stops at the first to finish: the receive loop, the send
loop (a bounded queue fed by the hub), the heartbeat, and the slow-consumer guard. A client
that cannot keep up is disconnected (1013) rather than buffered without limit; it reconnects
and resyncs, which is cheaper than unbounded memory on the gateway.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.realtime.events import build_event, doc_channel, job_channel, user_channel
from app.realtime.hub import Hub
from app.realtime.presence import PresenceStore
from app.realtime.protocol import (
    MAX_MESSAGE_BYTES,
    JobWatch,
    Join,
    Leave,
    Ping,
    PresenceUpdate,
    client_message,
)

log = get_logger(__name__)

# Close codes (4000-4999 are application defined).
CLOSE_UNAUTHORIZED = 4401
CLOSE_IDLE = 4408
CLOSE_RATE_LIMITED = 4429
CLOSE_TOO_BIG = 1009
CLOSE_SLOW_CONSUMER = 1013
CLOSE_INTERNAL = 1011


class DisconnectedError(Exception):
    """The peer went away."""


class Socket(Protocol):
    async def receive_text(self) -> str: ...
    async def send_text(self, data: str) -> None: ...
    async def close(self, code: int, reason: str = "") -> None: ...


@dataclass(frozen=True, slots=True)
class Identity:
    id: uuid.UUID
    name: str


class Access(Protocol):
    """Permission checks for the gateway. Every join goes through `permissions.can`."""

    async def identity(self, user_id: uuid.UUID) -> Identity | None: ...
    async def can_read_document(self, user_id: uuid.UUID, document_id: uuid.UUID) -> bool: ...
    async def can_watch_job(self, user_id: uuid.UUID, job_id: uuid.UUID) -> bool: ...


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    heartbeat_seconds: float = 25.0
    idle_after_seconds: float = 65.0  # two missed heartbeats plus slack
    max_rooms: int = 20
    max_jobs: int = 50
    presence_min_interval: float = 0.04  # clients throttle to 20 Hz; tolerate jitter
    queue_size: int = 512
    burst: float = 60.0  # message rate limit: token bucket
    refill_per_second: float = 40.0


@dataclass
class _Bucket:
    capacity: float
    refill: float
    tokens: float = 0.0
    stamp: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self.tokens = self.capacity

    def take(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.stamp) * self.refill)
        self.stamp = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


class _CloseError(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class Gateway:
    def __init__(
        self,
        *,
        redis: Redis,
        hub: Hub,
        presence: PresenceStore,
        access: Access,
        config: GatewayConfig | None = None,
    ) -> None:
        self.redis = redis
        self.hub = hub
        self.presence = presence
        self.access = access
        self.config = config or GatewayConfig()
        self.sessions: set[Session] = set()

    async def serve(self, socket: Socket, user: Identity) -> None:
        session = Session(self, socket, user)
        self.sessions.add(session)
        try:
            await session.run()
        finally:
            self.sessions.discard(session)

    async def publish(self, channel: str, event_type: str, payload: dict[str, Any]) -> None:
        with contextlib.suppress(RedisError, OSError):
            await self.redis.publish(channel, build_event(event_type, payload))


class Session:
    def __init__(self, gateway: Gateway, socket: Socket, user: Identity) -> None:
        self.gw = gateway
        self.cfg = gateway.config
        self.socket = socket
        self.user = user
        self.id = uuid.uuid4().hex
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=self.cfg.queue_size)
        self.overflow = asyncio.Event()
        self.rooms: dict[uuid.UUID, dict[str, Any]] = {}
        self.presence_at: dict[uuid.UUID, float] = {}
        self.jobs: set[uuid.UUID] = set()
        self.last_seen = time.monotonic()
        self.bucket = _Bucket(self.cfg.burst, self.cfg.refill_per_second)

    # ------------------------------------------------------------ hub listener

    def deliver(self, message: str) -> None:
        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull:
            self.overflow.set()

    def send(self, event_type: str, payload: dict[str, Any]) -> None:
        self.deliver(build_event(event_type, payload))

    def error(self, code: str, message: str, ref: str | None = None) -> None:
        data: dict[str, Any] = {"code": code, "message": message}
        if ref is not None:
            data["ref"] = ref
        self.send("error", data)

    # ------------------------------------------------------------ lifecycle

    async def run(self) -> None:
        code, reason = 1000, ""
        try:
            await self.gw.hub.subscribe(user_channel(self.user.id), self)
            self.send(
                "ready",
                {
                    "connection_id": self.id,
                    "user": {"id": str(self.user.id), "name": self.user.name},
                    "heartbeat_seconds": self.cfg.heartbeat_seconds,
                },
            )
            tasks = [
                asyncio.create_task(self._receive_loop()),
                asyncio.create_task(self._send_loop()),
                asyncio.create_task(self._heartbeat_loop()),
                asyncio.create_task(self.overflow.wait()),
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            for t in done:
                exc = t.exception() if not t.cancelled() else None
                if isinstance(exc, _CloseError):
                    code, reason = exc.code, exc.reason
                elif isinstance(exc, DisconnectedError):
                    code = 0
                elif exc is not None:
                    log.exception("realtime_session_failed", exc_info=exc)
                    code, reason = CLOSE_INTERNAL, "internal error"
            if self.overflow.is_set():
                code, reason = CLOSE_SLOW_CONSUMER, "slow consumer"
        except (RedisError, OSError):
            log.warning("realtime_redis_unavailable")
            code, reason = CLOSE_INTERNAL, "event stream unavailable"
        finally:
            await self._cleanup()
        if code:
            with contextlib.suppress(Exception):
                await self.socket.close(code, reason)

    async def _cleanup(self) -> None:
        for document_id in list(self.rooms):
            await self._leave(document_id)
        for job_id in list(self.jobs):
            await self.gw.hub.unsubscribe(job_channel(job_id), self)
        self.jobs.clear()
        await self.gw.hub.unsubscribe(user_channel(self.user.id), self)

    async def _send_loop(self) -> None:
        while True:
            message = await self.queue.get()
            await self.socket.send_text(message)

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.heartbeat_seconds)
            if time.monotonic() - self.last_seen > self.cfg.idle_after_seconds:
                raise _CloseError(CLOSE_IDLE, "heartbeat timeout")
            self.send("ping", {})
            await self._refresh_rooms()

    async def _refresh_rooms(self) -> None:
        """Keep presence entries alive and drop rooms the user may no longer read."""
        for document_id, entry in list(self.rooms.items()):
            if not await self.gw.access.can_read_document(self.user.id, document_id):
                await self._leave(document_id)
                self.send("left", {"document_id": str(document_id), "reason": "forbidden"})
                continue
            with contextlib.suppress(RedisError, OSError):
                await self.gw.presence.put(document_id, entry)

    async def _receive_loop(self) -> None:
        while True:
            raw = await self.socket.receive_text()
            self.last_seen = time.monotonic()
            if len(raw.encode()) > MAX_MESSAGE_BYTES:
                raise _CloseError(CLOSE_TOO_BIG, "message too large")
            if not self.bucket.take():
                raise _CloseError(CLOSE_RATE_LIMITED, "too many messages")
            await self._handle(raw)

    # ------------------------------------------------------------ messages

    async def _handle(self, raw: str) -> None:
        try:
            msg = client_message.validate_python(json.loads(raw))
        except (ValueError, ValidationError):
            self.error("invalid_message", "Unrecognised or malformed message")
            return
        if isinstance(msg, Ping):
            if msg.type == "ping":
                self.send("pong", {})
        elif isinstance(msg, Join):
            await self._join(msg.document_id)
        elif isinstance(msg, Leave):
            if msg.document_id in self.rooms:
                await self._leave(msg.document_id)
            self.send("left", {"document_id": str(msg.document_id), "reason": "requested"})
        elif isinstance(msg, PresenceUpdate):
            await self._presence(msg)
        else:
            await self._job(msg)

    async def _join(self, document_id: uuid.UUID) -> None:
        ref = str(document_id)
        if document_id not in self.rooms:
            if len(self.rooms) >= self.cfg.max_rooms:
                self.error("too_many_rooms", "Leave a document before joining another", ref)
                return
            # Same answer for "missing" and "forbidden": never reveal that a document exists.
            if not await self.gw.access.can_read_document(self.user.id, document_id):
                self.error("document_not_found", "Document not found", ref)
                return
            entry: dict[str, Any] = {
                "document_id": ref,
                "connection_id": self.id,
                "user": {"id": str(self.user.id), "name": self.user.name},
                "page": None,
                "cursor": None,
            }
            self.rooms[document_id] = entry
            await self.gw.hub.subscribe(doc_channel(document_id), self)
            await self.gw.presence.put(document_id, entry)
            await self.gw.publish(doc_channel(document_id), "presence.join", entry)
        members = await self.gw.presence.members(document_id)
        self.send("joined", {"document_id": ref, "presence": members})

    async def _leave(self, document_id: uuid.UUID) -> None:
        entry = self.rooms.pop(document_id, None)
        self.presence_at.pop(document_id, None)
        await self.gw.hub.unsubscribe(doc_channel(document_id), self)
        if entry is not None:
            with contextlib.suppress(RedisError, OSError):
                await self.gw.presence.remove(document_id, self.id)
            await self.gw.publish(
                doc_channel(document_id),
                "presence.leave",
                {"document_id": str(document_id), "connection_id": self.id, "user": entry["user"]},
            )

    async def _presence(self, msg: PresenceUpdate) -> None:
        entry = self.rooms.get(msg.document_id)
        if entry is None:
            self.error("not_joined", "Join the document first", str(msg.document_id))
            return
        now = time.monotonic()
        if now - self.presence_at.get(msg.document_id, 0.0) < self.cfg.presence_min_interval:
            return  # over 20 Hz: drop, the next update supersedes it anyway
        self.presence_at[msg.document_id] = now
        entry["page"] = msg.page
        entry["cursor"] = msg.cursor.model_dump() if msg.cursor else None
        with contextlib.suppress(RedisError, OSError):
            await self.gw.presence.put(msg.document_id, entry)
        await self.gw.publish(doc_channel(msg.document_id), "presence.update", entry)

    async def _job(self, msg: JobWatch) -> None:
        ref = str(msg.job_id)
        if msg.type == "job.unwatch":
            if msg.job_id in self.jobs:
                self.jobs.discard(msg.job_id)
                await self.gw.hub.unsubscribe(job_channel(msg.job_id), self)
            return
        if msg.job_id not in self.jobs:
            if len(self.jobs) >= self.cfg.max_jobs:
                self.error("too_many_jobs", "Stop watching a job first", ref)
                return
            if not await self.gw.access.can_watch_job(self.user.id, msg.job_id):
                self.error("job_not_found", "Job not found", ref)
                return
            self.jobs.add(msg.job_id)
            await self.gw.hub.subscribe(job_channel(msg.job_id), self)
        self.send("watching", {"job_id": ref})
