"""The realtime process end to end over a real WebSocket handshake (Starlette TestClient):
ticket auth, Origin checks, single-use tickets, and the ticket endpoint on the API."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest
from fakeredis import FakeAsyncRedis, FakeServer
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.config import Settings
from app.core.redis import get_redis
from app.realtime.gateway import CLOSE_UNAUTHORIZED, Identity
from app.realtime.main import create_realtime_app
from app.realtime.tickets import TICKET_PREFIX, issue_ticket, redeem_ticket
from tests.conftest import FakeWorld, MakeUser

ORIGIN = "http://localhost:5173"


class Access:
    def __init__(self) -> None:
        self.users: dict[uuid.UUID, Identity] = {}
        self.docs: set[tuple[uuid.UUID, uuid.UUID]] = set()

    async def identity(self, user_id: uuid.UUID) -> Identity | None:
        return self.users.get(user_id)

    async def can_read_document(self, user_id: uuid.UUID, document_id: uuid.UUID) -> bool:
        return (user_id, document_id) in self.docs

    async def can_watch_job(self, user_id: uuid.UUID, job_id: uuid.UUID) -> bool:
        return False


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def access() -> Access:
    return Access()


@pytest.fixture
def client(settings: Settings, server: FakeServer, access: Access) -> Iterator[TestClient]:
    redis = FakeAsyncRedis(server=server, decode_responses=True)
    app = create_realtime_app(settings, redis=redis, access=access)
    with TestClient(app) as c:
        yield c


def ticket_for(client: TestClient, user_id: uuid.UUID) -> str:
    redis = client.app.state.redis  # type: ignore[attr-defined]
    return client.portal.call(lambda: issue_ticket(redis, user_id, ttl_seconds=60))  # type: ignore[union-attr]


def test_health(client: TestClient) -> None:
    assert client.get("/health/live").json() == {"status": "ok"}
    assert client.get("/health/ready").json() == {"status": "ok"}


def test_valid_ticket_connects_once(client: TestClient, access: Access) -> None:
    ada = Identity(uuid.uuid4(), "ada")
    access.users[ada.id] = ada
    doc = uuid.uuid4()
    access.docs.add((ada.id, doc))
    ticket = ticket_for(client, ada.id)

    with client.websocket_connect(f"/ws?ticket={ticket}", headers={"origin": ORIGIN}) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready" and ready["data"]["user"]["name"] == "ada"
        ws.send_json({"type": "join", "document_id": str(doc)})
        joined = ws.receive_json()
        if joined["type"] == "presence.join":
            joined = ws.receive_json()
        assert joined["type"] == "joined" and joined["data"]["document_id"] == str(doc)

    # The ticket was consumed by the first handshake.
    with (
        client.websocket_connect(f"/ws?ticket={ticket}", headers={"origin": ORIGIN}) as ws,
        pytest.raises(WebSocketDisconnect) as exc,
    ):
        ws.receive_json()
    assert exc.value.code == CLOSE_UNAUTHORIZED


@pytest.mark.parametrize("query", ["", "?ticket=", "?ticket=forged", "?ticket=" + "x" * 500])
def test_missing_or_bad_ticket_is_refused(client: TestClient, query: str) -> None:
    with (
        client.websocket_connect(f"/ws{query}", headers={"origin": ORIGIN}) as ws,
        pytest.raises(WebSocketDisconnect) as exc,
    ):
        ws.receive_json()
    assert exc.value.code == CLOSE_UNAUTHORIZED


def test_inactive_user_is_refused(client: TestClient) -> None:
    ticket = ticket_for(client, uuid.uuid4())  # no such (active) user
    with (
        client.websocket_connect(f"/ws?ticket={ticket}", headers={"origin": ORIGIN}) as ws,
        pytest.raises(WebSocketDisconnect) as exc,
    ):
        ws.receive_json()
    assert exc.value.code == CLOSE_UNAUTHORIZED


def test_foreign_origin_is_refused_before_the_ticket_is_spent(
    client: TestClient, access: Access, server: FakeServer
) -> None:
    ada = Identity(uuid.uuid4(), "ada")
    access.users[ada.id] = ada
    ticket = ticket_for(client, ada.id)
    with (
        pytest.raises(WebSocketDisconnect) as exc,
        client.websocket_connect(f"/ws?ticket={ticket}", headers={"origin": "https://evil.test"}),
    ):
        pass
    assert exc.value.code == 1008
    with client.websocket_connect(f"/ws?ticket={ticket}", headers={"origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "ready"


async def test_tickets_are_hashed_single_use_and_expire() -> None:
    redis = FakeAsyncRedis(server=FakeServer(), decode_responses=True)
    user = uuid.uuid4()
    ticket = await issue_ticket(redis, user, ttl_seconds=60)
    keys = await redis.keys(TICKET_PREFIX + "*")
    assert len(keys) == 1 and ticket not in keys[0]  # only a hash is stored
    assert 0 < await redis.ttl(keys[0]) <= 60
    assert await redeem_ticket(redis, ticket) == user
    assert await redeem_ticket(redis, ticket) is None
    assert await redeem_ticket(redis, None) is None


async def test_ticket_endpoint(
    api: httpx.AsyncClient, app: FastAPI, world: FakeWorld, make_user: MakeUser
) -> None:
    app.dependency_overrides[get_redis] = lambda: world.redis
    assert (await api.post("/api/v1/realtime/ticket")).status_code == 401
    ada = await make_user("ada")
    r = await api.post("/api/v1/realtime/ticket", headers=ada.headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["expires_in"] == 60 and len(body["ticket"]) >= 40
    assert await redeem_ticket(world.redis, body["ticket"]) == ada.user.id
