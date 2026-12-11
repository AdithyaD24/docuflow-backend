"""Workspace + membership endpoints: happy path, 403, 404, 422 for each (spec §17)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
import pytest

from app.core.config import Settings
from app.core.security import TokenPurpose, create_token
from app.models import User
from app.models.enums import WorkspaceRole
from tests.conftest import PASSWORD, FakeWorld


@dataclass
class Actor:
    user: User
    headers: dict[str, str]


MakeUser = Callable[[str], Awaitable[Actor]]


@pytest.fixture
def make_user(world: FakeWorld, settings: Settings) -> MakeUser:
    async def _make(name: str) -> Actor:
        user = await world.auth_service(settings).register(
            email=f"{name}@example.com", name=name.title(), password=PASSWORD
        )
        token, _ = create_token(
            settings, subject=user.id, purpose=TokenPurpose.ACCESS, ttl_seconds=600
        )
        return Actor(user, {"Authorization": f"Bearer {token}"})

    return _make


async def _create_ws(api: httpx.AsyncClient, owner: Actor, name: str = "Legal") -> str:
    r = await api.post("/api/v1/workspaces", json={"name": name}, headers=owner.headers)
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _add(
    api: httpx.AsyncClient, ws: str, actor: Actor, email: str, role: str
) -> httpx.Response:
    return await api.post(
        f"/api/v1/workspaces/{ws}/members",
        json={"email": email, "role": role},
        headers=actor.headers,
    )


async def test_requires_auth(api: httpx.AsyncClient) -> None:
    assert (await api.get("/api/v1/workspaces")).status_code == 401


async def test_create_and_list(api: httpx.AsyncClient, make_user: MakeUser) -> None:
    owner = await make_user("owner")
    ws = await _create_ws(api, owner, "  Legal  ")
    r = await api.get("/api/v1/workspaces", headers=owner.headers)
    assert r.status_code == 200
    items = r.json()["items"]
    assert {i["name"] for i in items} == {"Owner's workspace", "Legal"}
    legal = next(i for i in items if i["id"] == ws)
    assert legal["my_role"] == "owner"


@pytest.mark.parametrize("payload", [{}, {"name": ""}, {"name": "   "}, {"name": "x" * 201}])
async def test_create_validation(
    api: httpx.AsyncClient, make_user: MakeUser, payload: dict[str, str]
) -> None:
    owner = await make_user("owner")
    r = await api.post("/api/v1/workspaces", json=payload, headers=owner.headers)
    assert r.status_code == 422


async def test_list_paginates(api: httpx.AsyncClient, make_user: MakeUser) -> None:
    owner = await make_user("owner")
    for i in range(4):
        await _create_ws(api, owner, f"ws{i}")
    seen: list[str] = []
    cursor = None
    while True:
        params = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = (await api.get("/api/v1/workspaces", params=params, headers=owner.headers)).json()
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 5  # 4 + personal


async def test_bad_cursor_is_400(api: httpx.AsyncClient, make_user: MakeUser) -> None:
    owner = await make_user("owner")
    r = await api.get("/api/v1/workspaces", params={"cursor": "!!!"}, headers=owner.headers)
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_cursor"


async def test_get_workspace_404_for_outsider_and_unknown(
    api: httpx.AsyncClient, make_user: MakeUser
) -> None:
    owner, outsider = await make_user("owner"), await make_user("outsider")
    ws = await _create_ws(api, owner)
    assert (await api.get(f"/api/v1/workspaces/{ws}", headers=owner.headers)).status_code == 200
    r = await api.get(f"/api/v1/workspaces/{ws}", headers=outsider.headers)
    assert r.status_code == 404  # existence not revealed
    assert r.json()["code"] == "workspace_not_found"
    r = await api.get(f"/api/v1/workspaces/{uuid.uuid4()}", headers=owner.headers)
    assert r.status_code == 404
    r = await api.get("/api/v1/workspaces/not-a-uuid", headers=owner.headers)
    assert r.status_code == 422


async def test_add_member_happy_path(api: httpx.AsyncClient, make_user: MakeUser) -> None:
    owner, bob = await make_user("owner"), await make_user("bob")
    ws = await _create_ws(api, owner)
    r = await _add(api, ws, owner, "BOB@example.com", "editor")
    assert r.status_code == 201, r.text
    assert r.json()["role"] == "editor"
    members = await api.get(f"/api/v1/workspaces/{ws}/members", headers=bob.headers)
    assert members.status_code == 200
    assert {m["role"] for m in members.json()["items"]} == {"owner", "editor"}


@pytest.mark.parametrize("actor_role", ["viewer", "editor"])
async def test_add_member_forbidden_for_non_admins(
    api: httpx.AsyncClient,
    make_user: MakeUser,
    actor_role: str,
) -> None:
    owner, actor = await make_user("owner"), await make_user("actor")
    await make_user("carol")
    ws = await _create_ws(api, owner)
    await _add(api, ws, owner, "actor@example.com", actor_role)
    r = await _add(api, ws, actor, "carol@example.com", "viewer")
    assert r.status_code == 403
    assert r.json()["code"] == "permission_denied"


async def test_add_member_404_for_outsider(api: httpx.AsyncClient, make_user: MakeUser) -> None:
    owner, outsider = await make_user("owner"), await make_user("outsider")
    ws = await _create_ws(api, owner)
    r = await _add(api, ws, outsider, "outsider@example.com", "admin")
    assert r.status_code == 404


async def test_add_member_rules(api: httpx.AsyncClient, make_user: MakeUser) -> None:
    owner, admin = await make_user("owner"), await make_user("admin")
    await make_user("bob")
    ws = await _create_ws(api, owner)
    assert (await _add(api, ws, owner, "admin@example.com", "admin")).status_code == 201
    # Admins may add editors/viewers but not other admins; nobody may add an owner.
    assert (await _add(api, ws, admin, "bob@example.com", "admin")).status_code == 403
    r = await _add(api, ws, owner, "bob@example.com", "owner")
    assert r.status_code == 400
    assert r.json()["code"] == "cannot_assign_owner"
    assert (await _add(api, ws, admin, "bob@example.com", "viewer")).status_code == 201
    r = await _add(api, ws, admin, "bob@example.com", "viewer")
    assert r.status_code == 409
    r = await _add(api, ws, admin, "ghost@example.com", "viewer")
    assert r.status_code == 404
    assert r.json()["code"] == "user_not_found"
    assert (await _add(api, ws, owner, "not-an-email", "viewer")).status_code == 422
    assert (await _add(api, ws, owner, "bob@example.com", "superuser")).status_code == 422


async def test_remove_member_rules(
    api: httpx.AsyncClient,
    make_user: MakeUser,
    world: FakeWorld,
) -> None:
    owner, admin, ed = await make_user("owner"), await make_user("admin"), await make_user("ed")
    ws = await _create_ws(api, owner)
    await _add(api, ws, owner, "admin@example.com", "admin")
    await _add(api, ws, owner, "ed@example.com", "editor")
    base = f"/api/v1/workspaces/{ws}/members"

    # Editors can't remove others; admins can't remove the owner.
    assert (await api.delete(f"{base}/{admin.user.id}", headers=ed.headers)).status_code == 403
    assert (await api.delete(f"{base}/{owner.user.id}", headers=admin.headers)).status_code == 403
    assert (await api.delete(f"{base}/{uuid.uuid4()}", headers=admin.headers)).status_code == 404
    # The owner can't leave; others can.
    r = await api.delete(f"{base}/{owner.user.id}", headers=owner.headers)
    assert r.status_code == 409
    assert (await api.delete(f"{base}/{ed.user.id}", headers=ed.headers)).status_code == 204
    # Only the owner removes admins.
    assert (await api.delete(f"{base}/{admin.user.id}", headers=owner.headers)).status_code == 204

    roles = {m.role for (w, _), m in world.db.members.items() if str(w) == ws}
    assert roles == {WorkspaceRole.OWNER}
    # Removed members lose access entirely.
    assert (await api.get(f"/api/v1/workspaces/{ws}", headers=ed.headers)).status_code == 404
