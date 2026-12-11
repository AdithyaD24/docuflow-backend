"""Liveness / readiness probes (spec §14). Mounted at the root, outside /api/v1."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Literal

import anyio
from fastapi import APIRouter, Response, status
from pydantic import BaseModel
from sqlalchemy import text

from app.core.logging import get_logger
from app.core.redis import get_redis
from app.db.session import get_async_engine
from app.storage.s3 import check_bucket

router = APIRouter(prefix="/health", tags=["health"])
log = get_logger(__name__)

CHECK_TIMEOUT_SECONDS = 3.0


class CheckResult(BaseModel):
    status: Literal["ok", "error"]
    latency_ms: float
    error: str | None = None


class ReadinessResponse(BaseModel):
    status: Literal["ok", "error"]
    checks: dict[str, CheckResult]


async def check_database() -> None:
    async with get_async_engine().connect() as conn:
        await conn.execute(text("SELECT 1"))


async def check_redis() -> None:
    await get_redis().ping()


async def check_storage() -> None:
    await anyio.to_thread.run_sync(check_bucket)


# Module-level registry so tests can swap in fakes.
READINESS_CHECKS: dict[str, Callable[[], Awaitable[None]]] = {
    "database": check_database,
    "redis": check_redis,
    "storage": check_storage,
}


async def _run(name: str, check: Callable[[], Awaitable[None]]) -> CheckResult:
    start = time.perf_counter()
    try:
        with anyio.fail_after(CHECK_TIMEOUT_SECONDS):
            await check()
    except Exception as exc:
        log.warning("readiness_check_failed", check=name, exc_type=type(exc).__name__)
        return CheckResult(
            status="error",
            latency_ms=round((time.perf_counter() - start) * 1000, 2),
            error=type(exc).__name__,  # never leak connection strings / internals
        )
    return CheckResult(status="ok", latency_ms=round((time.perf_counter() - start) * 1000, 2))


@router.get("/live", summary="Liveness probe")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get(
    "/ready",
    summary="Readiness probe (DB, Redis, S3)",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse}},
)
async def ready(response: Response) -> ReadinessResponse:
    results: dict[str, CheckResult] = {}

    async def run_one(name: str, check: Callable[[], Awaitable[None]]) -> None:
        results[name] = await _run(name, check)

    async with anyio.create_task_group() as tg:
        for name, check in READINESS_CHECKS.items():
            tg.start_soon(run_one, name, check)

    healthy = all(r.status == "ok" for r in results.values())
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        status="ok" if healthy else "error", checks=dict(sorted(results.items()))
    )
