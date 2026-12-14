"""The realtime gateway against fake Redis (pub/sub + hashes) and fake sockets: rooms,
permission checks on join, presence fan-out and throttling, job watching, heartbeats,
abuse limits, slow consumers and the hub's resync after a broken event stream."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from fakeredis import FakeAsyncRedis, FakeServer

from app.realtime.events import build_event, doc_channel, job_channel, user_channel
from app.realtime.gateway import (
    CLOSE_IDLE,
    CLOSE_RATE_LIMITED,
    CLOSE_SLOW_CONSUMER,
    CLOSE_TOO_BIG,
    DisconnectedError,
    Gateway,
    GatewayConfig,
    Identity,
)
from app.realtime.hub import Hub
from app.realtime.presence import PresenceStore, presence_key

TIMEOUT = 2.0


class FakeSocket:
    def __init__(self, *, block_sends: bool = False) -> None:
        self.inbox: asyncio.Queue[str | None] = asyncio.Queue()
        self.outbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.closed: tuple[int, str] | None = None
        self.closed_event = asyncio.Event()
        self.unblock = asyncio.Event()
        if not block_sends:
            self.unblock.set()

    async def receive_text(self) -> str:
        msg = await self.inbox.get()
        if msg is None:
            raise DisconnectedError
        return msg

    async def send_text(self, data: str) -> None:
        await self.unblock.wait()
        await self.outbox.put(json.loads(data))

    async def close(self, code: int, reason: str = "") -> None:
        self.closed = (code, reason)
        self.closed_event.set()

    def send(self, message: dict[str, Any] | str) -> None:
        self.inbox.put_nowait(message if isinstance(message, str) else json.dumps(message))

    async def next(self, event_type: str, *, not_from: str | None = None) -> dict[str, Any]:
        """The next message of `event_type`, skipping others (e.g. heartbeat pings) and, with
        `not_from`, the echo of this connection's own presence (clients filter it the same way)."""

        async def find() -> dict[str, Any]:
            while True:
                msg = await self.outbox.get()
                if msg["type"] != event_type:
                    continue
                if not_from and msg["data"].get("connection_id") == not_from:
                    continue
                return msg

        return await asyncio.wait_for(find(), TIMEOUT)

    async def nothing(self, event_type: str, wait: float = 0.15) -> None:
        await asyncio.sleep(wait)
        while not self.outbox.empty():
            assert self.outbox.get_nowait()["type"] != event_type


@dataclass
class FakeAccess:
    readable: set[tuple[uuid.UUID, uuid.UUID]] = field(default_factory=set)
    jobs: set[tuple[uuid.UUID, uuid.UUID]] = field(default_factory=set)

    async def identity(self, user_id: uuid.UUID) -> Identity | None:
        return Identity(user_id, "x")

    async def can_read_document(self, user_id: uuid.UUID, document_id: uuid.UUID) -> bool:
        return (user_id, document_id) in self.readable

    async def can_watch_job(self, user_id: uuid.UUID, job_id: uuid.UUID) -> bool:
        return (user_id, job_id) in self.jobs


@dataclass
class Rig:
    redis: FakeAsyncRedis
    hub: Hub
    access: FakeAccess
    gateway: Gateway
    tasks: list[tuple[FakeSocket, asyncio.Task[None]]] = field(default_factory=list)

    async def connect(self, name: str, *, socket: FakeSocket | None = None) -> Conn:
        sock = socket or FakeSocket()
        ident = Identity(uuid.uuid4(), name)
        task = asyncio.create_task(self.gateway.serve(sock, ident))
        self.tasks.append((sock, task))
        if sock.unblock.is_set():
            ready = await sock.next("ready")
            assert ready["data"]["user"] == {"id": str(ident.id), "name": name}
            return Conn(sock, ident, ready["data"]["connection_id"], task)
        return Conn(sock, ident, "", task)

    async def publish(self, channel: str, event_type: str, data: dict[str, Any]) -> None:
        await self.redis.publish(channel, build_event(event_type, data))


@dataclass
class Conn:
    sock: FakeSocket
    user: Identity
    id: str
    task: asyncio.Task[None]

    async def join(self, doc: uuid.UUID) -> dict[str, Any]:
        self.sock.send({"type": "join", "document_id": str(doc)})
        return await self.sock.next("joined")

    async def disconnect(self) -> None:
        self.sock.inbox.put_nowait(None)
        await asyncio.wait_for(self.task, TIMEOUT)


def make_rig(config: GatewayConfig | None = None) -> Rig:
    redis = FakeAsyncRedis(server=FakeServer(), decode_responses=True)
    hub = Hub(redis, poll_timeout=0.01)
    access = FakeAccess()
    gw = Gateway(redis=redis, hub=hub, presence=PresenceStore(redis), access=access, config=config)
    return Rig(redis, hub, access, gw)


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    r = make_rig()
    yield r
    await shutdown(r)


async def shutdown(r: Rig) -> None:
    for sock, task in r.tasks:
        sock.unblock.set()
        sock.inbox.put_nowait(None)
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), TIMEOUT)
    await r.hub.close()


def readable(r: Rig, *conns: Conn) -> uuid.UUID:
    doc = uuid.uuid4()
    r.access.readable |= {(c.user.id, doc) for c in conns}
    return doc


# ------------------------------------------------------------------ rooms and fan-out


async def test_user_channel_delivers_notifications(rig: Rig) -> None:
    ada = await rig.connect("ada")
    await rig.publish(user_channel(ada.user.id), "notification.new", {"id": "n1"})
    msg = await ada.sock.next("notification.new")
    assert msg == {"v": 1, "type": "notification.new", "data": {"id": "n1"}}


async def test_join_requires_read_permission_and_hides_existence(rig: Rig) -> None:
    ada = await rig.connect("ada")
    secret = uuid.uuid4()
    ada.sock.send({"type": "join", "document_id": str(secret)})
    err = await ada.sock.next("error")
    assert err["data"] == {
        "code": "document_not_found",
        "message": "Document not found",
        "ref": str(secret),
    }
    await rig.publish(doc_channel(secret), "annotation.created", {"id": "a"})
    await ada.sock.nothing("annotation.created")
    assert doc_channel(secret) not in rig.hub.channels


async def test_two_people_see_each_others_events_and_presence(rig: Rig) -> None:
    ada = await rig.connect("ada")
    bob = await rig.connect("bob")
    doc = readable(rig, ada, bob)

    joined = await ada.join(doc)
    assert [p["user"]["name"] for p in joined["data"]["presence"]] == ["ada"]
    joined = await bob.join(doc)
    assert sorted(p["user"]["name"] for p in joined["data"]["presence"]) == ["ada", "bob"]
    hello = await ada.sock.next("presence.join", not_from=ada.id)
    assert hello["data"]["connection_id"] == bob.id and hello["data"]["user"]["name"] == "bob"

    # Events the API publishes after commit reach everybody in the room, once.
    await rig.publish(doc_channel(doc), "annotation.created", {"id": "a1"})
    assert (await ada.sock.next("annotation.created"))["data"] == {"id": "a1"}
    assert (await bob.sock.next("annotation.created"))["data"] == {"id": "a1"}

    bob.sock.send(
        {"type": "presence.update", "document_id": str(doc), "page": 2, "cursor": {"x": 1, "y": 2}}
    )
    moved = await ada.sock.next("presence.update", not_from=ada.id)
    assert moved["data"]["page"] == 2 and moved["data"]["cursor"] == {"x": 1.0, "y": 2.0}
    assert moved["data"]["connection_id"] == bob.id and moved["data"]["document_id"] == str(doc)

    await bob.disconnect()
    bye = await ada.sock.next("presence.leave", not_from=ada.id)
    assert bye["data"]["connection_id"] == bob.id and bye["data"]["document_id"] == str(doc)
    members = await rig.gateway.presence.members(doc)
    assert [m["user"]["name"] for m in members] == ["ada"]


async def test_leave_stops_delivery_and_unsubscribes(rig: Rig) -> None:
    ada = await rig.connect("ada")
    doc = readable(rig, ada)
    await ada.join(doc)
    await ada.join(doc)  # joining twice is harmless
    assert doc_channel(doc) in rig.hub.channels
    ada.sock.send({"type": "leave", "document_id": str(doc)})
    left = await ada.sock.next("left")
    assert left["data"] == {"document_id": str(doc), "reason": "requested"}
    assert doc_channel(doc) not in rig.hub.channels
    assert await rig.redis.hlen(presence_key(doc)) == 0
    await rig.publish(doc_channel(doc), "annotation.created", {"id": "a"})
    await ada.sock.nothing("annotation.created")


async def test_presence_needs_a_joined_room_and_is_throttled(rig: Rig) -> None:
    ada = await rig.connect("ada")
    bob = await rig.connect("bob")
    doc = readable(rig, ada, bob)
    ada.sock.send({"type": "presence.update", "document_id": str(doc), "page": 1})
    assert (await ada.sock.next("error"))["data"]["code"] == "not_joined"

    await ada.join(doc)
    await bob.join(doc)
    for page in range(5):  # a burst far above 20 Hz: only the first gets through
        ada.sock.send({"type": "presence.update", "document_id": str(doc), "page": page})
    first = await bob.sock.next("presence.update")
    assert first["data"]["page"] == 0
    await bob.sock.nothing("presence.update")
    await asyncio.sleep(0.05)
    ada.sock.send({"type": "presence.update", "document_id": str(doc), "page": 9})
    assert (await bob.sock.next("presence.update"))["data"]["page"] == 9


async def test_job_watch_is_permission_checked(rig: Rig) -> None:
    ada = await rig.connect("ada")
    job, other = uuid.uuid4(), uuid.uuid4()
    rig.access.jobs.add((ada.user.id, job))
    ada.sock.send({"type": "job.watch", "job_id": str(other)})
    assert (await ada.sock.next("error"))["data"]["code"] == "job_not_found"
    ada.sock.send({"type": "job.watch", "job_id": str(job)})
    assert (await ada.sock.next("watching"))["data"] == {"job_id": str(job)}
    await rig.publish(job_channel(job), "job.progress", {"progress": 40})
    assert (await ada.sock.next("job.progress"))["data"] == {"progress": 40}
    ada.sock.send({"type": "job.unwatch", "job_id": str(job)})
    await asyncio.sleep(0.05)
    assert job_channel(job) not in rig.hub.channels


async def test_room_and_job_limits() -> None:
    r = make_rig(GatewayConfig(max_rooms=1, max_jobs=1))
    try:
        ada = await r.connect("ada")
        d1, d2 = readable(r, ada), readable(r, ada)
        await ada.join(d1)
        ada.sock.send({"type": "join", "document_id": str(d2)})
        assert (await ada.sock.next("error"))["data"]["code"] == "too_many_rooms"
        j1, j2 = uuid.uuid4(), uuid.uuid4()
        r.access.jobs |= {(ada.user.id, j1), (ada.user.id, j2)}
        ada.sock.send({"type": "job.watch", "job_id": str(j1)})
        await ada.sock.next("watching")
        ada.sock.send({"type": "job.watch", "job_id": str(j2)})
        assert (await ada.sock.next("error"))["data"]["code"] == "too_many_jobs"
    finally:
        await shutdown(r)


# ------------------------------------------------------------------ protocol and abuse


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        json.dumps({"type": "teleport"}),
        json.dumps({"type": "join", "document_id": "nope"}),
        json.dumps({"type": "join", "document_id": str(uuid.uuid4()), "extra": 1}),
        json.dumps({"type": "presence.update", "document_id": str(uuid.uuid4()), "page": -1}),
        json.dumps(
            {"type": "presence.update", "document_id": str(uuid.uuid4()), "cursor": {"x": 1e9}}
        ),
        json.dumps({"type": "ping", "v": 2}),
    ],
)
async def test_malformed_messages_get_an_error_and_the_socket_stays_open(
    rig: Rig, raw: str
) -> None:
    ada = await rig.connect("ada")
    ada.sock.send(raw)
    assert (await ada.sock.next("error"))["data"]["code"] == "invalid_message"
    ada.sock.send({"type": "ping"})
    await ada.sock.next("pong")
    assert ada.sock.closed is None


async def test_oversized_message_closes_the_socket(rig: Rig) -> None:
    ada = await rig.connect("ada")
    ada.sock.send("x" * 5000)
    await asyncio.wait_for(ada.sock.closed_event.wait(), TIMEOUT)
    assert ada.sock.closed == (CLOSE_TOO_BIG, "message too large")


async def test_message_flood_closes_the_socket() -> None:
    r = make_rig(GatewayConfig(burst=5, refill_per_second=1))
    try:
        ada = await r.connect("ada")
        for _ in range(10):
            ada.sock.send({"type": "ping"})
        await asyncio.wait_for(ada.sock.closed_event.wait(), TIMEOUT)
        assert ada.sock.closed == (CLOSE_RATE_LIMITED, "too many messages")
    finally:
        await shutdown(r)


async def test_cleanup_after_disconnect(rig: Rig) -> None:
    ada = await rig.connect("ada")
    doc = readable(rig, ada)
    job = uuid.uuid4()
    rig.access.jobs.add((ada.user.id, job))
    await ada.join(doc)
    ada.sock.send({"type": "job.watch", "job_id": str(job)})
    await ada.sock.next("watching")
    await ada.disconnect()
    assert rig.hub.channels == set()
    assert rig.gateway.sessions == set()
    assert ada.sock.closed is None  # the peer left; nothing to close


# ------------------------------------------------------------------ heartbeats


async def test_heartbeat_pings_refresh_presence_and_drop_revoked_rooms() -> None:
    r = make_rig(GatewayConfig(heartbeat_seconds=0.05, idle_after_seconds=5))
    try:
        ada = await r.connect("ada")
        doc = readable(r, ada)
        await ada.join(doc)
        await ada.sock.next("ping")
        r.access.readable.clear()  # e.g. removed from the workspace
        left = await ada.sock.next("left")
        assert left["data"] == {"document_id": str(doc), "reason": "forbidden"}
        assert doc_channel(doc) not in r.hub.channels
    finally:
        await shutdown(r)


async def test_silent_client_is_disconnected() -> None:
    r = make_rig(GatewayConfig(heartbeat_seconds=0.03, idle_after_seconds=0.05))
    try:
        ada = await r.connect("ada")
        await asyncio.wait_for(ada.sock.closed_event.wait(), TIMEOUT)
        assert ada.sock.closed == (CLOSE_IDLE, "heartbeat timeout")
    finally:
        await shutdown(r)


async def test_slow_consumer_is_disconnected_instead_of_buffered() -> None:
    r = make_rig(GatewayConfig(queue_size=3))
    try:
        sock = FakeSocket(block_sends=True)
        ada = await r.connect("ada", socket=sock)
        await asyncio.sleep(0.05)
        for i in range(10):
            await r.publish(user_channel(ada.user.id), "notification.new", {"i": i})
        await asyncio.wait_for(sock.closed_event.wait(), TIMEOUT)
        assert sock.closed == (CLOSE_SLOW_CONSUMER, "slow consumer")
    finally:
        await shutdown(r)


# ------------------------------------------------------------------ hub


async def test_hub_resyncs_listeners_after_the_event_stream_breaks(rig: Rig) -> None:
    ada = await rig.connect("ada")
    pubsub = rig.hub._pubsub
    original = pubsub.get_message
    failures = iter([True])

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        if next(failures, False):
            raise ConnectionError("redis went away")
        return await original(*args, **kwargs)

    pubsub.get_message = flaky
    msg = await asyncio.wait_for(ada.sock.next("resync"), 3)
    assert msg["data"] == {"reason": "event_stream_interrupted"}
    await rig.publish(user_channel(ada.user.id), "notification.new", {"after": True})
    assert (await ada.sock.next("notification.new"))["data"] == {"after": True}


async def test_presence_store_prunes_stale_entries() -> None:
    redis = FakeAsyncRedis(server=FakeServer(), decode_responses=True)
    now = [1000.0]
    store = PresenceStore(redis, clock=lambda: now[0])
    doc = uuid.uuid4()
    await store.put(doc, {"connection_id": "a", "user": {"id": "1", "name": "a"}})
    now[0] += 60
    await store.put(doc, {"connection_id": "b", "user": {"id": "2", "name": "b"}})
    await redis.hset(presence_key(doc), "junk", "{not json")
    now[0] += 30  # a is 90 s old (a crashed gateway), b is 30 s old
    assert [m["connection_id"] for m in await store.members(doc)] == ["b"]
    assert sorted(await redis.hkeys(presence_key(doc))) == ["b"]
    assert 0 < await redis.ttl(presence_key(doc)) <= 120
