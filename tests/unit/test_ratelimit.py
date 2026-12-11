from __future__ import annotations

from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.ratelimit import SlidingWindowRateLimiter


async def test_allows_up_to_limit_then_blocks() -> None:
    limiter = SlidingWindowRateLimiter(FakeAsyncRedis())
    results = [await limiter.hit("k", limit=3, window_seconds=60) for _ in range(4)]
    assert [r.allowed for r in results] == [True, True, True, False]
    assert results[2].remaining == 0
    assert 1 <= results[3].retry_after <= 61


async def test_keys_are_independent() -> None:
    limiter = SlidingWindowRateLimiter(FakeAsyncRedis())
    for _ in range(3):
        await limiter.hit("a", limit=3, window_seconds=60)
    assert (await limiter.hit("b", limit=3, window_seconds=60)).allowed


class _BrokenRedis(FakeAsyncRedis):
    def pipeline(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        raise RedisConnectionError("down")


async def test_fails_open_when_redis_is_down() -> None:
    limiter = SlidingWindowRateLimiter(_BrokenRedis())
    assert (await limiter.hit("k", limit=1, window_seconds=60)).allowed
