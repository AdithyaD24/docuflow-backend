"""Auth + workspaces end-to-end on real Postgres (SQL repositories, CITEXT, row locks)."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import CSRF_COOKIE, CSRF_HEADER, REFRESH_COOKIE
from app.models import RefreshToken, User, WorkspaceMember
from tests.conftest import PASSWORD
from tests.fakes import FakeMailer

pytestmark = pytest.mark.integration

SqlApi = tuple[httpx.AsyncClient, FakeMailer]


async def _refresh(api: httpx.AsyncClient, token: str) -> httpx.Response:
    api.cookies.set(REFRESH_COOKIE, token, domain="test.local", path="/api/v1/auth")
    return await api.post(
        "/api/v1/auth/refresh", headers={CSRF_HEADER: api.cookies.get(CSRF_COOKIE) or ""}
    )


async def test_register_login_refresh_reuse(sql_api: SqlApi, db: AsyncSession) -> None:
    api, mailer = sql_api
    r = await api.post(
        "/api/v1/auth/register",
        json={"email": "Ada@Example.com", "name": "Ada", "password": PASSWORD},
    )
    assert r.status_code == 201, r.text
    assert (await db.scalar(select(func.count()).select_from(WorkspaceMember))) == 1

    # CITEXT: login is case-insensitive.
    r = await api.post(
        "/api/v1/auth/login", json={"email": "ADA@example.COM", "password": PASSWORD}
    )
    assert r.status_code == 200, r.text
    first = api.cookies.get(REFRESH_COOKIE)
    assert first

    r = await _refresh(api, first)
    assert r.status_code == 200, r.text
    second = api.cookies.get(REFRESH_COOKIE)
    assert second and second != first

    r = await _refresh(api, first)  # replay
    assert r.status_code == 401
    assert r.json()["code"] == "refresh_token_reused"

    # Revocation was committed even though the request failed.
    db.expire_all()
    tokens = (await db.scalars(select(RefreshToken))).all()
    assert len(tokens) == 2
    assert all(t.revoked_at is not None for t in tokens)
    assert (await _refresh(api, second)).status_code == 401

    token = mailer.last_to("ada@example.com").token
    assert (await api.post("/api/v1/auth/verify-email", json={"token": token})).status_code == 204
    user = await db.scalar(select(User))
    await db.refresh(user)
    assert user is not None and user.email_verified_at is not None


async def test_workspace_membership_on_postgres(sql_api: SqlApi) -> None:
    api, _ = sql_api
    headers = {}
    for name in ("owner", "bob"):
        await api.post(
            "/api/v1/auth/register",
            json={"email": f"{name}@example.com", "name": name, "password": PASSWORD},
        )
        login = await api.post(
            "/api/v1/auth/login", json={"email": f"{name}@example.com", "password": PASSWORD}
        )
        headers[name] = {"Authorization": f"Bearer {login.json()['access_token']}"}

    ws = await api.post("/api/v1/workspaces", json={"name": "Legal"}, headers=headers["owner"])
    assert ws.status_code == 201, ws.text
    ws_id = ws.json()["id"]
    r = await api.post(
        f"/api/v1/workspaces/{ws_id}/members",
        json={"email": "BOB@example.com", "role": "viewer"},
        headers=headers["owner"],
    )
    assert r.status_code == 201, r.text
    r = await api.get(f"/api/v1/workspaces/{ws_id}/members", headers=headers["bob"])
    assert {m["role"] for m in r.json()["items"]} == {"owner", "viewer"}
    r = await api.post(
        f"/api/v1/workspaces/{ws_id}/members",
        json={"email": "owner@example.com", "role": "viewer"},
        headers=headers["bob"],
    )
    assert r.status_code == 403
    listing = await api.get("/api/v1/workspaces", headers=headers["bob"])
    assert len(listing.json()["items"]) == 2  # personal + Legal
