from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from app.core.errors import PROBLEM_JSON, ConflictError, NotFoundError


class Body(BaseModel):
    name: str
    size: int


@pytest.fixture
def app_with_routes(app: FastAPI) -> FastAPI:
    @app.get("/_t/missing")
    async def missing() -> None:
        raise NotFoundError("Document not found", code="document_not_found")

    @app.get("/_t/conflict")
    async def conflict() -> None:
        raise ConflictError(headers={"ETag": '"3"'})

    @app.post("/_t/validate")
    async def validate(body: Body) -> Body:
        return body

    @app.get("/_t/crash")
    async def crash() -> None:
        raise RuntimeError("database password is hunter2")

    return app


@pytest.fixture
async def c(app_with_routes: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app_with_routes, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_app_error_is_problem_json(c: httpx.AsyncClient) -> None:
    r = await c.get("/_t/missing")
    assert r.status_code == 404
    assert r.headers["content-type"] == PROBLEM_JSON
    body = r.json()
    assert body["code"] == "document_not_found"
    assert body["detail"] == "Document not found"
    assert body["type"].endswith("/document_not_found")
    assert body["instance"] == "/_t/missing"
    assert body["errors"] == []


async def test_app_error_headers_preserved(c: httpx.AsyncClient) -> None:
    r = await c.get("/_t/conflict")
    assert r.status_code == 409
    assert r.headers["etag"] == '"3"'


async def test_validation_error_lists_fields(c: httpx.AsyncClient) -> None:
    r = await c.post("/_t/validate", json={"name": "x"})
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "validation_error"
    assert any(e["loc"][-1] == "size" for e in body["errors"])


async def test_unknown_route_is_problem_json(c: httpx.AsyncClient) -> None:
    r = await c.get("/nope")
    assert r.status_code == 404
    assert r.headers["content-type"] == PROBLEM_JSON
    assert r.json()["code"] == "not_found"


async def test_unhandled_error_hides_internals(c: httpx.AsyncClient) -> None:
    r = await c.get("/_t/crash")
    assert r.status_code == 500
    assert r.json()["code"] == "internal_error"
    assert "hunter2" not in r.text
