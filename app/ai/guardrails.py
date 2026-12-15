"""Guardrails around AI calls (spec §10): token accounting, input limits, safe logging.

- Quotas: the worker adds each call's real token usage to the monthly Redis counters the API
  checks before queuing work (`app.core.ai_quota`).
- Prompt-injection hygiene lives in the prompts (document text is a separate, delimited block
  described as untrusted data) and in the providers (document blocks, never string-joined
  into instructions).
- Logs never contain document text, questions or answers: only ids, sizes and token counts.
"""

from __future__ import annotations

import uuid

from redis import Redis
from redis.exceptions import RedisError

from app.core.ai_quota import TTL_SECONDS, month, user_key, workspace_key
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.metrics import AI_TOKENS_KEY

log = get_logger(__name__)

MAX_QUESTION_CHARS = 4000
HISTORY_TURNS = 10  # previous question/answer pairs sent with a chat question
SNIPPET_CHARS = 300


def record_usage(user_id: uuid.UUID, workspace_id: uuid.UUID, tokens: int) -> None:
    if tokens <= 0:
        return
    period = month()
    try:
        redis = Redis.from_url(str(get_settings().redis_url), socket_connect_timeout=3)
        with redis.pipeline(transaction=True) as pipe:
            for key in (user_key(user_id, period), workspace_key(workspace_id, period)):
                pipe.incrby(key, tokens)
                pipe.expire(key, TTL_SECONDS)
            pipe.incrby(AI_TOKENS_KEY, tokens)  # all-time total for /metrics
            pipe.execute()
    except RedisError:
        log.warning("ai_usage_record_failed", tokens=tokens)
