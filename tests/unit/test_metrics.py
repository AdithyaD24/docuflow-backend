from __future__ import annotations

import fakeredis
import httpx
import pytest
from prometheus_client import CollectorRegistry
from pydantic import SecretStr

from app.api import metrics as metrics_api
from app.core.config import Settings
from app.core.metrics import (
    AI_TOKENS_KEY,
    RedisCollector,
    WorkerStats,
    authorized,
    registry,
    render,
)


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def collector(server: fakeredis.FakeServer) -> RedisCollector:
    stats = fakeredis.FakeRedis(server=server)
    return RedisCollector(stats=stats, broker=stats, queues=("ingest", "ai"))


@pytest.fixture
def with_token(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, collector: RedisCollector
) -> None:
    configured = settings.model_copy(update={"metrics_token": SecretStr("s3cret")})
    monkeypatch.setattr(metrics_api, "get_settings", lambda: configured)
    monkeypatch.setattr(metrics_api, "_collector", lambda: collector)


def sample(reg: CollectorRegistry, name: str, labels: dict[str, str] | None = None) -> float:
    value = reg.get_sample_value(name, labels or {})
    assert value is not None, name
    return value


def test_authorized_needs_a_configured_matching_bearer_token() -> None:
    assert authorized("Bearer abc", "abc")
    assert not authorized("Bearer abd", "abc")
    assert not authorized("abc", "abc")
    assert not authorized(None, "abc")
    assert not authorized("Bearer ", None)


def test_worker_stats_feed_counters_and_a_cumulative_histogram(
    server: fakeredis.FakeServer, collector: RedisCollector
) -> None:
    stats = WorkerStats(fakeredis.FakeRedis(server=server))
    stats.record_task("ingest.run", "SUCCESS", 0.3)
    stats.record_task("ingest.run", "SUCCESS", 4.0)
    stats.record_task("ingest.run", "FAILURE", 900.0)
    broker = fakeredis.FakeRedis(server=server)
    broker.rpush("ai", "t1", "t2")
    broker.incrby(AI_TOKENS_KEY, 1234)

    reg = CollectorRegistry()
    reg.register(collector)
    jobs = "docuflow_jobs_total"
    assert sample(reg, jobs, {"task": "ingest.run", "state": "SUCCESS"}) == 2
    assert sample(reg, jobs, {"task": "ingest.run", "state": "FAILURE"}) == 1
    hist = "docuflow_job_duration_seconds_bucket"
    assert sample(reg, hist, {"task": "ingest.run", "le": "0.5"}) == 1
    assert sample(reg, hist, {"task": "ingest.run", "le": "5.0"}) == 2
    assert sample(reg, hist, {"task": "ingest.run", "le": "300.0"}) == 2
    assert sample(reg, hist, {"task": "ingest.run", "le": "+Inf"}) == 3
    assert sample(reg, "docuflow_job_duration_seconds_count", {"task": "ingest.run"}) == 3
    assert sample(reg, "docuflow_job_duration_seconds_sum", {"task": "ingest.run"}) == 904.3
    assert sample(reg, "docuflow_queue_depth", {"queue": "ai"}) == 2
    assert sample(reg, "docuflow_queue_depth", {"queue": "ingest"}) == 0
    assert sample(reg, "docuflow_ai_tokens_total") == 1234
    assert sample(reg, "docuflow_metrics_redis_up") == 1


def test_collector_reports_redis_down_instead_of_failing() -> None:
    class Down(fakeredis.FakeRedis):
        def hgetall(self, name: bytes | str | memoryview[int]) -> dict[bytes | str, bytes | str]:
            import redis  # noqa: PLC0415

            raise redis.exceptions.ConnectionError("down")

    reg = CollectorRegistry()
    down = Down()
    reg.register(RedisCollector(stats=down, broker=down, queues=("ai",)))
    assert sample(reg, "docuflow_metrics_redis_up") == 0
    assert reg.get_sample_value("docuflow_queue_depth", {"queue": "ai"}) is None


async def test_metrics_is_404_without_a_configured_token(client: httpx.AsyncClient) -> None:
    r = await client.get("/metrics", headers={"Authorization": "Bearer anything"})
    assert r.status_code == 404


@pytest.mark.usefixtures("with_token")
async def test_metrics_rejects_a_wrong_token(client: httpx.AsyncClient) -> None:
    assert (await client.get("/metrics")).status_code == 404
    r = await client.get("/metrics", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 404


@pytest.mark.usefixtures("with_token")
async def test_metrics_counts_requests_by_route_template(client: httpx.AsyncClient) -> None:
    await client.get("/api/v1/documents/0190c0de-0000-7000-8000-000000000001")
    r = await client.get("/metrics", headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    body = r.text
    assert 'route="/api/v1/documents/{document_id}"' in body
    assert "0190c0de-0000-7000-8000-000000000001" not in body
    assert "docuflow_http_request_duration_seconds_bucket" in body
    assert "docuflow_queue_depth" in body
    assert 'route="/metrics"' not in body


def test_registry_renders_the_default_registry() -> None:
    body, content_type = render(registry())
    assert b"docuflow_http_requests_total" in body or b"docuflow_http_request" in body
    assert content_type.startswith("text/plain")
