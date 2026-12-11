"""Redis sliding-window rate limiter (spec §11)."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    remaining: int
    retry_after: int


class SlidingWindowRateLimiter:
    def __init__(self, redis: Redis, *, prefix: str = "rl") -> None:
        self.redis = redis
        self.prefix = prefix

    async def hit(self, key: str, *, limit: int, window_seconds: int) -> RateLimitResult:
        """Record one attempt and report whether it is within `limit` per window.

        Fails open if Redis is unreachable: auth stays available, and the event is logged.
        """
        now = time.time()
        rkey = f"{self.prefix}:{key}"
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.zremrangebyscore(rkey, 0, now - window_seconds)
                pipe.zadd(rkey, {f"{now}:{uuid.uuid4().hex}": now})
                pipe.zcard(rkey)
                pipe.zrange(rkey, 0, 0, withscores=True)
                pipe.expire(rkey, window_seconds)
                _, _, count, oldest, _ = await pipe.execute()
        except RedisError:
            log.warning("rate_limiter_unavailable", key=self.prefix)
            return RateLimitResult(allowed=True, remaining=limit, retry_after=0)

        count = int(count)
        if count <= limit:
            return RateLimitResult(allowed=True, remaining=limit - count, retry_after=0)
        oldest_ts = float(oldest[0][1]) if oldest else now
        retry_after = max(1, int(oldest_ts + window_seconds - now) + 1)
        return RateLimitResult(allowed=False, remaining=0, retry_after=retry_after)
