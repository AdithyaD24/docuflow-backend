"""Phase 5 acceptance on real Postgres + Redis, through a real uvicorn gateway and real
WebSocket clients: two people see each other's highlights within 500 ms; a reconnecting
client resyncs with `?since=`; mentions arrive live, in the inbox and by email; the gateway
refuses rooms the user cannot read and drops rooms whose access is revoked."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import uvicorn
from redis.asyncio import Redis
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from websockets.asyncio.client import ClientConnection, connect

from app.api import deps
from app.core.config import Settings
from app.models import DocumentPermission
from app.models.enums import DocumentRole
from app.realtime.access import DbAccess
from app.realtime.gateway import GatewayConfig
from app.realtime.main import create_realtime_app
from app.services.gateways import RedisEventPublisher
from tests.fakes import FakeMailer
from tests.integration.world import Actor, DocsWorld

pytestmark = pytest.mark.integration

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
LIVE_BUDGET_SECONDS = 0.5  # spec §16 Phase 5 acceptance
HIGHLIGHT: dict[str, Any] = {
    "page_index": 0,
    "type": "highlight",
    "geometry": {"rects": [[72, 700, 300, 712]]},
    "style": {"color": "#ffd400"},
}


@pytest.fixture
def gateway_url(settings: Settings) -> Iterator[str]:
    """The realtime process on a free port, in its own thread and event loop (as in prod:
    a separate process). NullPool, so no DB connection is shared across event loops."""
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"], poolclass=NullPool)
    app = create_realtime_app(
        settings,
        redis=Redis.from_url(REDIS_URL, decode_responses=True),
        access=DbAccess(async_sessionmaker(engine, expire_on_commit=False)),
        config=GatewayConfig(heartbeat_seconds=0.3, idle_after_seconds=30),
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="auto"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "gateway did not start"
        time.sleep(0.02)
    yield f"ws://127.0.0.1:{port}/ws"
    server.should_exit = True
    thread.join(10)


@pytest.fixture
def live(world: DocsWorld, app: Any) -> DocsWorld:
    """Publish events to real Redis instead of recording them."""
    app.dependency_overrides[deps.get_event_publisher] = RedisEventPublisher
    return world


class Client:
    def __init__(self, ws: ClientConnection) -> None:
        self.ws = ws
        self.connection_id = ""

    async def send(self, message: dict[str, Any]) -> None:
        await self.ws.send(json.dumps(message))

    async def next(
        self, event_type: str, wait: float = 3.0, *, about: str | None = None
    ) -> dict[str, Any]:
        """Next message of that type, skipping heartbeats and our own presence echoes."""

        async def find() -> dict[str, Any]:
            while True:
                msg: dict[str, Any] = json.loads(await self.ws.recv())
                if msg["type"] == "ping":
                    await self.send({"type": "pong"})
                    continue
                if msg["type"] != event_type:
                    continue
                if msg["data"].get("connection_id") == self.connection_id != "":
                    continue
                if about is not None and msg["data"].get("id") != about:
                    continue  # e.g. the echo of an earlier event of our own
                return msg

        return await asyncio.wait_for(find(), wait)

    async def join(self, doc_id: str) -> dict[str, Any]:
        await self.send({"type": "join", "document_id": doc_id})
        return await self.next("joined")


@asynccontextmanager
async def online(world: DocsWorld, who: Actor, url: str) -> AsyncIterator[Client]:
    r = await world.api.post("/api/v1/realtime/ticket", headers=who.headers)
    assert r.status_code == 200, r.text
    async with connect(f"{url}?ticket={r.json()['ticket']}") as ws:
        client = Client(ws)
        ready = await client.next("ready")
        client.connection_id = ready["data"]["connection_id"]
        yield client


async def setup(world: DocsWorld) -> tuple[Actor, Actor, str]:
    ada, bob = await world.user("ada"), await world.user("bob")
    doc_id, _ = await world.upload(ada, world.pdf(pages=2))
    await world.share(doc_id, bob, DocumentRole.COMMENTER, by=ada)
    return ada, bob, doc_id


async def test_two_browsers_see_each_others_highlights_within_500ms(
    live: DocsWorld, gateway_url: str
) -> None:
    world = live
    ada, bob, doc_id = await setup(world)
    async with online(world, ada, gateway_url) as a, online(world, bob, gateway_url) as b:
        await a.join(doc_id)
        joined = await b.join(doc_id)
        assert {p["user"]["name"] for p in joined["data"]["presence"]} == {"ada", "bob"}
        assert (await a.next("presence.join"))["data"]["user"]["name"] == "bob"

        latencies = []
        for author, viewer in ((a, b), (b, a), (a, b)):
            who = ada if author is a else bob
            started = time.perf_counter()
            r = await world.api.post(
                f"/api/v1/documents/{doc_id}/annotations", json=HIGHLIGHT, headers=who.headers
            )
            assert r.status_code == 201, r.text
            seen = await viewer.next("annotation.created", about=r.json()["id"])
            latencies.append(time.perf_counter() - started)
            assert seen["data"]["geometry"] == r.json()["geometry"]
        assert max(latencies) < LIVE_BUDGET_SECONDS, latencies

        await b.send(
            {
                "type": "presence.update",
                "document_id": doc_id,
                "page": 1,
                "cursor": {"x": 5, "y": 9},
            }
        )
        cursor = await a.next("presence.update")
        assert cursor["data"]["page"] == 1 and cursor["data"]["user"]["name"] == "bob"


async def test_reconnect_resyncs_changes_made_while_offline(
    live: DocsWorld, gateway_url: str
) -> None:
    world = live
    ada, bob, doc_id = await setup(world)
    url = f"/api/v1/documents/{doc_id}/annotations"
    first = (await world.api.post(url, json=HIGHLIGHT, headers=ada.headers)).json()

    async with online(world, bob, gateway_url) as b:
        await b.join(doc_id)
        synced_at = (await world.api.get(url, headers=bob.headers)).json()["synced_at"]
    # Bob is offline: Ada adds one annotation and deletes another.
    second = (await world.api.post(url, json=HIGHLIGHT, headers=ada.headers)).json()
    gone = await world.api.delete(
        f"/api/v1/annotations/{first['id']}", headers=ada.headers | {"If-Match": '"1"'}
    )
    assert gone.status_code == 204, gone.text

    async with online(world, bob, gateway_url) as b:
        await b.join(doc_id)
        delta = await world.api.get(url, params={"since": synced_at}, headers=bob.headers)
        items = {i["id"]: i for i in delta.json()["items"]}
        assert items[second["id"]]["deleted_at"] is None
        assert items[first["id"]]["deleted_at"] is not None  # the tombstone
        # …and live again from here on.
        third = (await world.api.post(url, json=HIGHLIGHT, headers=ada.headers)).json()
        await b.next("annotation.created", about=third["id"])


async def test_mentions_arrive_live_in_the_inbox_and_by_email(
    live: DocsWorld, gateway_url: str, sql_api: tuple[httpx.AsyncClient, FakeMailer]
) -> None:
    world = live
    ada, bob, doc_id = await setup(world)
    async with online(world, bob, gateway_url) as b:
        r = await world.api.post(
            f"/api/v1/documents/{doc_id}/threads",
            json={"page_index": 0, "body": f"@[bob](user:{bob.id}) can you check this?"},
            headers=ada.headers,
        )
        assert r.status_code == 201, r.text
        note = await b.next("notification.new")
    assert note["data"]["type"] == "comment.mention"
    assert note["data"]["payload"]["excerpt"] == "@bob can you check this?"

    inbox = (await world.api.get("/api/v1/notifications", headers=bob.headers)).json()
    assert inbox["unread_count"] == 1 and inbox["items"][0]["id"] == note["data"]["id"]
    read = await world.api.post(
        "/api/v1/notifications/read", json={"ids": [note["data"]["id"]]}, headers=bob.headers
    )
    assert read.json() == {"unread_count": 0}
    assert (await world.api.get("/api/v1/notifications", headers=ada.headers)).json()[
        "unread_count"
    ] == 0

    mail = sql_api[1].last_to("bob@example.com")
    assert mail.subject == "ada mentioned you in contract.pdf"
    assert f"/d/{doc_id}?thread={r.json()['id']}" in mail.body


async def test_rooms_are_permission_checked_and_revocation_is_enforced(
    live: DocsWorld, gateway_url: str, db: AsyncSession
) -> None:
    world = live
    ada, bob, doc_id = await setup(world)
    eve = await world.user("eve")
    async with online(world, eve, gateway_url) as e:
        await e.send({"type": "join", "document_id": doc_id})
        assert (await e.next("error"))["data"]["code"] == "document_not_found"
        await e.send({"type": "join", "document_id": str(uuid.uuid4())})
        assert (await e.next("error"))["data"]["code"] == "document_not_found"

    async with online(world, bob, gateway_url) as b:
        await b.join(doc_id)
        await db.execute(delete(DocumentPermission))
        await db.commit()
        left = await b.next("left", wait=5)  # the next heartbeat re-checks access
        assert left["data"] == {"document_id": doc_id, "reason": "forbidden"}
        await world.api.post(
            f"/api/v1/documents/{doc_id}/annotations", json=HIGHLIGHT, headers=ada.headers
        )
        with pytest.raises(TimeoutError):
            await b.next("annotation.created", wait=0.5)
