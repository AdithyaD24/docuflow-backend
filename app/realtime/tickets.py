"""One-time WebSocket tickets (spec §9).

Browsers cannot set headers on a WebSocket handshake, and a JWT in the URL would end up in
proxy and access logs. So the SPA trades its access token for a random ticket
(`POST /realtime/ticket`) that is valid for 60 s and for one connection only. Redis stores a
hash of the ticket, never the ticket itself.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid

from redis.asyncio import Redis

TICKET_PREFIX = "ws:ticket:"


def _key(ticket: str) -> str:
    return TICKET_PREFIX + hashlib.sha256(ticket.encode()).hexdigest()


async def issue_ticket(redis: Redis, user_id: uuid.UUID, *, ttl_seconds: int) -> str:
    ticket = secrets.token_urlsafe(32)
    await redis.set(_key(ticket), str(user_id), ex=ttl_seconds)
    return ticket


async def redeem_ticket(redis: Redis, ticket: str | None) -> uuid.UUID | None:
    """The ticket's user, consuming it (GETDEL, so a replayed ticket finds nothing)."""
    if not ticket or len(ticket) > 128:
        return None
    raw = await redis.getdel(_key(ticket))
    if raw is None:
        return None
    try:
        return uuid.UUID(raw.decode() if isinstance(raw, bytes) else str(raw))
    except ValueError:
        return None
