from __future__ import annotations

import httpx


async def test_request_id_generated(client: httpx.AsyncClient) -> None:
    r = await client.get("/health/live")
    assert len(r.headers["x-request-id"]) == 32


async def test_valid_inbound_request_id_is_echoed(client: httpx.AsyncClient) -> None:
    r = await client.get("/health/live", headers={"X-Request-ID": "abc-123-def-456"})
    assert r.headers["x-request-id"] == "abc-123-def-456"


async def test_malicious_inbound_request_id_is_replaced(client: httpx.AsyncClient) -> None:
    r = await client.get("/health/live", headers={"X-Request-ID": "bad\nid<script>"})
    assert r.headers["x-request-id"] != "bad\nid<script>"


async def test_security_headers(client: httpx.AsyncClient) -> None:
    r = await client.get("/health/live")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "strict-transport-security" not in r.headers  # only in staging/prod


async def test_cors_allowlist(client: httpx.AsyncClient) -> None:
    ok = await client.options(
        "/api/v1/meta",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
    )
    assert ok.headers["access-control-allow-origin"] == "http://localhost:5173"
    bad = await client.options(
        "/api/v1/meta",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in bad.headers


async def test_meta_reports_ai_disabled_by_default(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/meta")
    assert r.status_code == 200
    assert r.json()["features"] == {"ai": False}


async def test_openapi_served_under_v1(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/openapi.json")
    assert r.status_code == 200
    assert "/health/ready" in r.json()["paths"]
