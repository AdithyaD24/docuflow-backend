from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx
import pytest

from app.api import health


async def _ok() -> None:
    return None


async def _boom() -> None:
    raise ConnectionError("postgresql://user:secret@db/x refused")


@pytest.fixture
def fake_checks(monkeypatch: pytest.MonkeyPatch) -> dict[str, Callable[[], Awaitable[None]]]:
    checks: dict[str, Callable[[], Awaitable[None]]] = {
        "database": _ok,
        "redis": _ok,
        "storage": _ok,
    }
    monkeypatch.setattr(health, "READINESS_CHECKS", checks)
    return checks


async def test_live(client: httpx.AsyncClient) -> None:
    r = await client.get("/health/live")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


@pytest.mark.usefixtures("fake_checks")
async def test_ready_all_green(client: httpx.AsyncClient) -> None:
    r = await client.get("/health/ready")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert set(body["checks"]) == {"database", "redis", "storage"}


async def test_ready_reports_failure_without_leaking_details(
    client: httpx.AsyncClient, fake_checks: dict[str, Callable[[], Awaitable[None]]]
) -> None:
    fake_checks["database"] = _boom
    r = await client.get("/health/ready")
    assert r.status_code == 503
    db = r.json()["checks"]["database"]
    assert db["status"] == "error"
    assert db["error"] == "ConnectionError"
    assert "secret" not in r.text
    assert r.json()["checks"]["redis"]["status"] == "ok"
