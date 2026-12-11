"""Auth flows through the real routers and AuthService, with in-memory repositories."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from app.api.v1.auth import CSRF_COOKIE, CSRF_HEADER, REFRESH_COOKIE
from app.core.config import Settings, get_settings
from app.core.errors import PROBLEM_JSON
from app.models.enums import WorkspaceRole
from tests.conftest import PASSWORD, FakeWorld

EMAIL = "ada@example.com"


async def _register(api: httpx.AsyncClient, email: str = EMAIL) -> httpx.Response:
    return await api.post(
        "/api/v1/auth/register", json={"email": email, "name": "Ada", "password": PASSWORD}
    )


async def _login(api: httpx.AsyncClient, email: str = EMAIL) -> httpx.Response:
    return await api.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})


def _csrf(api: httpx.AsyncClient) -> dict[str, str]:
    return {CSRF_HEADER: api.cookies.get(CSRF_COOKIE) or ""}


async def _refresh(api: httpx.AsyncClient, refresh_token: str | None = None) -> httpx.Response:
    if refresh_token is not None:
        api.cookies.set(REFRESH_COOKIE, refresh_token, domain="test.local", path="/api/v1/auth")
    return await api.post("/api/v1/auth/refresh", headers=_csrf(api))


# ------------------------------------------------------------------ register / verify


async def test_register_creates_user_personal_workspace_and_sends_verification(
    api: httpx.AsyncClient, world: FakeWorld
) -> None:
    r = await _register(api, "  Ada@Example.COM ")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["email"] == EMAIL  # normalized
    assert body["email_verified"] is False
    assert "password" not in r.text

    user = next(iter(world.db.users.values()))
    assert user.password_hash and user.password_hash.startswith("$argon2id$")
    [member] = world.db.members.values()
    assert member.user_id == user.id and member.role is WorkspaceRole.OWNER
    assert world.mailer.last_to(EMAIL).subject.startswith("Verify")


async def test_register_duplicate_email_conflicts(api: httpx.AsyncClient) -> None:
    await _register(api)
    r = await _register(api, EMAIL.upper())
    assert r.status_code == 409
    assert r.json()["code"] == "email_taken"


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "not-an-email", "name": "A", "password": PASSWORD},
        {"email": EMAIL, "name": "A", "password": "short"},
        {"email": EMAIL, "name": "   ", "password": PASSWORD},
        {"email": EMAIL, "password": PASSWORD},
    ],
)
async def test_register_validation(api: httpx.AsyncClient, payload: dict[str, str]) -> None:
    r = await api.post("/api/v1/auth/register", json=payload)
    assert r.status_code == 422
    assert r.headers["content-type"] == PROBLEM_JSON


async def test_verify_email(api: httpx.AsyncClient, world: FakeWorld) -> None:
    await _register(api)
    token = world.mailer.last_to(EMAIL).token
    assert (await api.post("/api/v1/auth/verify-email", json={"token": token})).status_code == 204
    access = (await _login(api)).json()["access_token"]
    me = await api.get("/api/v1/users/me", headers={"Authorization": f"Bearer {access}"})
    assert me.json()["email_verified"] is True


async def test_verify_email_rejects_garbage(api: httpx.AsyncClient) -> None:
    r = await api.post("/api/v1/auth/verify-email", json={"token": "nope"})
    assert r.status_code == 401
    assert r.json()["code"] == "invalid_token"


# ------------------------------------------------------------------ login / me


async def test_login_sets_cookies_and_returns_access_token(api: httpx.AsyncClient) -> None:
    await _register(api)
    r = await _login(api)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 900
    set_cookie = r.headers.get_list("set-cookie")
    refresh_cookie = next(c for c in set_cookie if c.startswith(REFRESH_COOKIE))
    assert "HttpOnly" in refresh_cookie
    assert "Path=/api/v1/auth" in refresh_cookie
    assert "SameSite=lax" in refresh_cookie
    csrf_cookie = next(c for c in set_cookie if c.startswith(CSRF_COOKIE))
    assert "HttpOnly" not in csrf_cookie
    assert r.headers["cache-control"] == "no-store"

    me = await api.get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {body['access_token']}"}
    )
    assert me.status_code == 200
    assert me.json()["email"] == EMAIL


@pytest.mark.parametrize(
    ("email", "password"), [(EMAIL, "wrong password!"), ("nobody@example.com", PASSWORD)]
)
async def test_login_failures_are_indistinguishable(
    api: httpx.AsyncClient, email: str, password: str
) -> None:
    await _register(api)
    r = await api.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 401
    assert r.json()["code"] == "invalid_credentials"
    assert r.json()["detail"] == "Invalid email or password"


async def test_login_disabled_account(api: httpx.AsyncClient, world: FakeWorld) -> None:
    await _register(api)
    next(iter(world.db.users.values())).is_active = False
    r = await _login(api)
    assert r.status_code == 403
    assert r.json()["code"] == "account_disabled"


@pytest.mark.parametrize(
    "header",
    [None, "Bearer garbage", "Basic abc", "Bearer "],
    ids=["none", "bad", "basic", "empty"],
)
async def test_me_requires_valid_bearer(api: httpx.AsyncClient, header: str | None) -> None:
    headers = {"Authorization": header} if header else {}
    r = await api.get("/api/v1/users/me", headers=headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


# ------------------------------------------------------------------ refresh rotation


async def test_refresh_rotates_token(api: httpx.AsyncClient) -> None:
    await _register(api)
    await _login(api)
    first = api.cookies.get(REFRESH_COOKIE)
    r = await _refresh(api)
    assert r.status_code == 200, r.text
    second = api.cookies.get(REFRESH_COOKIE)
    assert second and second != first
    me = await api.get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {r.json()['access_token']}"}
    )
    assert me.status_code == 200


async def test_refresh_reuse_revokes_whole_family(api: httpx.AsyncClient, world: FakeWorld) -> None:
    """Phase 1 acceptance: replaying a rotated refresh token revokes the family."""
    await _register(api)
    await _login(api)
    stolen = api.cookies.get(REFRESH_COOKIE)
    assert stolen
    assert (await _refresh(api)).status_code == 200  # legitimate rotation
    current = api.cookies.get(REFRESH_COOKIE)
    assert current

    replay = await _refresh(api, stolen)  # attacker replays the old token
    assert replay.status_code == 401
    assert replay.json()["code"] == "refresh_token_reused"

    # The legitimate user's newest token is dead too.
    legit = await _refresh(api, current)
    assert legit.status_code == 401
    assert all(t.revoked_at is not None for t in world.db.tokens.values())


async def test_reuse_only_revokes_that_family(api: httpx.AsyncClient, world: FakeWorld) -> None:
    await _register(api)
    await _login(api)
    laptop = api.cookies.get(REFRESH_COOKIE)
    await _login(api)  # second device → second family
    phone = api.cookies.get(REFRESH_COOKIE)
    assert laptop and phone
    assert (await _refresh(api, laptop)).status_code == 200
    assert (await _refresh(api, laptop)).status_code == 401  # reuse → laptop family dead
    assert (await _refresh(api, phone)).status_code == 200  # phone session unaffected


async def test_refresh_requires_csrf(api: httpx.AsyncClient) -> None:
    await _register(api)
    await _login(api)
    r = await api.post("/api/v1/auth/refresh")
    assert r.status_code == 403
    assert r.json()["code"] == "csrf_failed"
    r = await api.post("/api/v1/auth/refresh", headers={CSRF_HEADER: "forged"})
    assert r.status_code == 403


async def test_refresh_without_cookie(api: httpx.AsyncClient) -> None:
    api.cookies.set(CSRF_COOKIE, "x", domain="test.local")
    r = await api.post("/api/v1/auth/refresh", headers={CSRF_HEADER: "x"})
    assert r.status_code == 401
    assert r.json()["code"] == "missing_refresh_token"


async def test_refresh_unknown_token(api: httpx.AsyncClient) -> None:
    api.cookies.set(CSRF_COOKIE, "x", domain="test.local")
    r = await _refresh(api, "not-a-real-token")
    assert r.status_code == 401
    assert r.json()["code"] == "invalid_refresh_token"


async def test_refresh_expired(api: httpx.AsyncClient, world: FakeWorld) -> None:
    from datetime import UTC, datetime, timedelta  # noqa: PLC0415

    await _register(api)
    await _login(api)
    for t in world.db.tokens.values():
        t.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    r = await _refresh(api)
    assert r.status_code == 401
    assert r.json()["code"] == "refresh_token_expired"


# ------------------------------------------------------------------ logout


async def test_logout_revokes_session_and_clears_cookies(
    api: httpx.AsyncClient, world: FakeWorld
) -> None:
    await _register(api)
    await _login(api)
    token = api.cookies.get(REFRESH_COOKIE)
    assert token
    r = await api.post("/api/v1/auth/logout", headers=_csrf(api))
    assert r.status_code == 204
    assert all(t.revoked_at is not None for t in world.db.tokens.values())
    assert not api.cookies.get(REFRESH_COOKIE)
    api.cookies.set(CSRF_COOKIE, "x", domain="test.local")
    assert (await _refresh(api, token)).status_code == 401


async def test_logout_requires_csrf(api: httpx.AsyncClient) -> None:
    r = await api.post("/api/v1/auth/logout")
    assert r.status_code == 403


# ------------------------------------------------------------------ password reset


async def test_forgot_password_does_not_reveal_accounts(
    api: httpx.AsyncClient, world: FakeWorld
) -> None:
    await _register(api)
    sent_before = len(world.mailer.sent)
    a = await api.post("/api/v1/auth/forgot-password", json={"email": EMAIL})
    b = await api.post("/api/v1/auth/forgot-password", json={"email": "ghost@example.com"})
    assert a.status_code == b.status_code == 202
    assert a.json() == b.json()
    assert len(world.mailer.sent) == sent_before + 1


async def test_reset_password_is_single_use_and_signs_out_everywhere(
    api: httpx.AsyncClient, world: FakeWorld
) -> None:
    await _register(api)
    await _login(api)
    await api.post("/api/v1/auth/forgot-password", json={"email": EMAIL})
    token = world.mailer.last_to(EMAIL).token
    new = "a brand new passphrase"

    r = await api.post("/api/v1/auth/reset-password", json={"token": token, "new_password": new})
    assert r.status_code == 204
    assert all(t.revoked_at is not None for t in world.db.tokens.values())

    again = await api.post(
        "/api/v1/auth/reset-password", json={"token": token, "new_password": "another one!!"}
    )
    assert again.status_code == 401

    assert (await _login(api)).status_code == 401  # old password gone
    ok = await api.post("/api/v1/auth/login", json={"email": EMAIL, "password": new})
    assert ok.status_code == 200


async def test_verification_token_cannot_reset_password(
    api: httpx.AsyncClient, world: FakeWorld
) -> None:
    await _register(api)
    verify_token = world.mailer.last_to(EMAIL).token
    r = await api.post(
        "/api/v1/auth/reset-password",
        json={"token": verify_token, "new_password": "attacker password"},
    )
    assert r.status_code == 401


# ------------------------------------------------------------------ rate limiting


async def test_auth_endpoints_are_rate_limited_per_ip(
    api: httpx.AsyncClient, app: FastAPI, settings: Settings
) -> None:
    app.dependency_overrides[get_settings] = lambda: settings.model_copy(
        update={"auth_rate_limit_per_minute": 5}
    )
    statuses = [
        (await api.post("/api/v1/auth/login", json={"email": EMAIL, "password": "x"})).status_code
        for _ in range(6)
    ]
    assert statuses == [401] * 5 + [429]
    r = await api.post("/api/v1/auth/login", json={"email": EMAIL, "password": "x"})
    assert r.json()["code"] == "rate_limited"
    assert int(r.headers["retry-after"]) >= 1
