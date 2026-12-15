"""Prometheus metrics (spec §14).

Three sources, one scrape:

- **HTTP** (`MetricsMiddleware`): request count and latency per method + route *template*
  (`/api/v1/documents/{document_id}`), never the raw path, so ids don't explode cardinality.
  Under gunicorn set `PROMETHEUS_MULTIPROC_DIR` and every worker process is aggregated.
- **Workers** (`WorkerStats`): Celery tasks run in other processes and hosts, so they add to
  small Redis hashes; `RedisCollector` turns them into counters and a histogram at scrape
  time. Queue depth is read live from the broker (`LLEN` of each queue).
- **Realtime**: the gateway exposes its own `/metrics` with an open-connections gauge.

`/metrics` is off unless `METRICS_TOKEN` is set, and then needs `Authorization: Bearer
<token>` (D-070): metrics reveal traffic patterns and route names, so they are not public.
"""

from __future__ import annotations

import hmac
import os
import re
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from prometheus_client.core import (
    CounterMetricFamily,
    GaugeMetricFamily,
    HistogramMetricFamily,
)
from prometheus_client.multiprocess import MultiProcessCollector
from prometheus_client.registry import REGISTRY, Collector
from redis import Redis
from redis.exceptions import RedisError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import get_logger

log = get_logger(__name__)

PREFIX = "docuflow"
JOBS_KEY = "metrics:jobs"  # field "<task>|<state>" -> count
JOB_SECONDS_KEY = "metrics:job_seconds"  # field "<task>" -> total seconds
JOB_BUCKETS_KEY = "metrics:job_buckets"  # field "<task>|<le>" -> count (non-cumulative)
AI_TOKENS_KEY = "metrics:ai_tokens"  # plain counter, added to by `app.ai.guardrails`
JOB_BUCKETS = (0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)

HTTP_REQUESTS = Counter(
    f"{PREFIX}_http_requests_total",
    "HTTP requests by method, route template and status code",
    ["method", "route", "status"],
)
HTTP_LATENCY = Histogram(
    f"{PREFIX}_http_request_duration_seconds",
    "HTTP request latency by method and route template",
    ["method", "route"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

# --------------------------------------------------------------------------- HTTP


_PARAM = re.compile(r"{([^}:]+)(?::[^}]+)?}")


def _route(scope: Scope) -> str:
    """The matched route's full template, e.g. `/api/v1/documents/{document_id}`.

    Included routers can report their route path without the router prefix, so the prefix
    is recovered from the request path: fill the template with the request's parameters
    and take whatever precedes it.
    """
    route = scope.get("route")
    template = getattr(route, "path", None)
    if not isinstance(template, str):
        return "unmatched"
    params = scope.get("path_params") or {}
    concrete = _PARAM.sub(lambda m: str(params.get(m.group(1), m.group(0))), template)
    path = str(scope.get("path", ""))
    if path.endswith(concrete):
        return path[: len(path) - len(concrete)] + template
    return template


class MetricsMiddleware:
    """Pure ASGI middleware, so streaming responses (SSE) are timed to their first byte."""

    def __init__(self, app: ASGIApp, *, skip: Iterable[str] = ("/metrics",)) -> None:
        self.app = app
        self.skip = frozenset(skip)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self.skip:
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
                HTTP_LATENCY.labels(scope["method"], _route(scope)).observe(
                    time.perf_counter() - start
                )
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            HTTP_REQUESTS.labels(scope["method"], _route(scope), str(status)).inc()


# ----------------------------------------------------------------------- workers


@dataclass(frozen=True, slots=True)
class WorkerStats:
    """Writes task outcomes to Redis (sync: called from Celery signal handlers)."""

    redis: Redis

    @classmethod
    def from_url(cls, url: str) -> WorkerStats:
        return cls(Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2))

    def record_task(self, task: str, state: str, seconds: float) -> None:
        le = next((b for b in JOB_BUCKETS if seconds <= b), None)
        bucket = "+Inf" if le is None else repr(le)
        try:
            with self.redis.pipeline(transaction=False) as pipe:
                pipe.hincrby(JOBS_KEY, f"{task}|{state}", 1)
                pipe.hincrbyfloat(JOB_SECONDS_KEY, task, seconds)
                pipe.hincrby(JOB_BUCKETS_KEY, f"{task}|{bucket}", 1)
                pipe.execute()
        except RedisError:
            log.warning("metrics_record_failed", task=task)


def _decode(raw: dict[bytes, bytes]) -> dict[str, str]:
    return {k.decode(): v.decode() for k, v in raw.items()}


class RedisCollector(Collector):
    """Exposes worker stats from Redis and live queue depth from the Celery broker."""

    def __init__(self, stats: Redis, broker: Redis, queues: Iterable[str]) -> None:
        self.stats = stats
        self.broker = broker
        self.queues = tuple(queues)

    def collect(self) -> Iterator[CounterMetricFamily | GaugeMetricFamily | HistogramMetricFamily]:
        up = GaugeMetricFamily(f"{PREFIX}_metrics_redis_up", "Whether worker stats were readable")
        try:
            jobs = _decode(self.stats.hgetall(JOBS_KEY))  # type: ignore[arg-type]
            seconds = _decode(self.stats.hgetall(JOB_SECONDS_KEY))  # type: ignore[arg-type]
            buckets = _decode(self.stats.hgetall(JOB_BUCKETS_KEY))  # type: ignore[arg-type]
            tokens = self.stats.get(AI_TOKENS_KEY)
            depth = {q: int(self.broker.llen(q)) for q in self.queues}
        except RedisError:
            up.add_metric([], 0)
            yield up
            return
        up.add_metric([], 1)
        yield up

        total = CounterMetricFamily(
            f"{PREFIX}_jobs", "Finished Celery tasks by task and state", labels=["task", "state"]
        )
        for field, count in sorted(jobs.items()):
            task, _, state = field.rpartition("|")
            total.add_metric([task, state], float(count))
        yield total

        hist = HistogramMetricFamily(
            f"{PREFIX}_job_duration_seconds", "Celery task run time", labels=["task"]
        )
        for task in sorted(seconds):
            running = 0.0
            cumulative: list[tuple[str, float]] = []
            for le in (*(repr(b) for b in JOB_BUCKETS), "+Inf"):
                running += float(buckets.get(f"{task}|{le}", 0))
                cumulative.append((le, running))
            hist.add_metric([task], cumulative, sum_value=float(seconds[task]))
        yield hist

        yield CounterMetricFamily(
            f"{PREFIX}_ai_tokens",
            "AI tokens used (input + output)",
            value=float(tokens) if isinstance(tokens, (bytes, str, int)) else 0.0,
        )

        queue = GaugeMetricFamily(
            f"{PREFIX}_queue_depth", "Tasks waiting in each Celery queue", labels=["queue"]
        )
        for name, n in depth.items():
            queue.add_metric([name], n)
        yield queue


# ------------------------------------------------------------------------ scrape


def registry(extra: Iterable[Collector] = ()) -> CollectorRegistry:
    """The registry to render: multiprocess-aggregated under gunicorn, else the default."""
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        reg = CollectorRegistry()
        MultiProcessCollector(reg)  # type: ignore[no-untyped-call]
    else:
        reg = CollectorRegistry()
        reg.register(_Default())
    for collector in extra:
        reg.register(collector)
    return reg


class _Default(Collector):
    """Re-exposes the process-default registry inside a per-scrape registry."""

    def collect(self) -> Iterator[object]:  # type: ignore[override]
        yield from REGISTRY.collect()


def render(reg: CollectorRegistry) -> tuple[bytes, str]:
    return generate_latest(reg), CONTENT_TYPE_LATEST


def authorized(header: str | None, token: str | None) -> bool:
    """`Bearer <token>` matches, compared in constant time; no token configured = closed."""
    if not token or not header or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header.removeprefix("Bearer ").encode(), token.encode())
