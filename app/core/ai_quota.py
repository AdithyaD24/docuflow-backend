"""Monthly AI token quotas per user and per workspace (spec §10), as Redis counters.

The API checks a quota before it queues AI work; the worker adds the tokens each call really
used. A request that starts just under the limit may finish a little over it: quotas are a
budget guard, not a billing ledger (`ai_messages` keeps the exact per-message counts).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

log = get_logger(__name__)

# Counters outlive their month by a few days, then expire on their own.
TTL_SECONDS = 35 * 24 * 3600


def month(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y%m")


def user_key(user_id: uuid.UUID, period: str) -> str:
    return f"ai:tokens:user:{user_id}:{period}"


def workspace_key(workspace_id: uuid.UUID, period: str) -> str:
    return f"ai:tokens:ws:{workspace_id}:{period}"


@dataclass(frozen=True, slots=True)
class QuotaState:
    user_used: int
    user_limit: int
    workspace_used: int
    workspace_limit: int

    @property
    def exceeded(self) -> bool:
        return self.user_used >= self.user_limit or self.workspace_used >= self.workspace_limit


class AIQuota:
    def __init__(self, redis: Redis, *, user_limit: int, workspace_limit: int) -> None:
        self.redis = redis
        self.user_limit = user_limit
        self.workspace_limit = workspace_limit

    async def state(self, user_id: uuid.UUID, workspace_id: uuid.UUID) -> QuotaState:
        """Fails open (zero used) when Redis is down: AI stays usable, and it is logged."""
        period = month()
        try:
            used_user, used_ws = await self.redis.mget(
                user_key(user_id, period), workspace_key(workspace_id, period)
            )
        except RedisError:
            log.warning("ai_quota_unavailable")
            used_user = used_ws = None
        return QuotaState(
            user_used=int(used_user or 0),
            user_limit=self.user_limit,
            workspace_used=int(used_ws or 0),
            workspace_limit=self.workspace_limit,
        )

    async def user_used(self, user_id: uuid.UUID) -> int:
        try:
            used = await self.redis.get(user_key(user_id, month()))
        except RedisError:
            log.warning("ai_quota_unavailable")
            used = None
        return int(used or 0)

    async def record(self, user_id: uuid.UUID, workspace_id: uuid.UUID, tokens: int) -> None:
        period = month()
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                for key in (user_key(user_id, period), workspace_key(workspace_id, period)):
                    pipe.incrby(key, tokens)
                    pipe.expire(key, TTL_SECONDS)
                await pipe.execute()
        except RedisError:
            log.warning("ai_quota_record_failed", tokens=tokens)
