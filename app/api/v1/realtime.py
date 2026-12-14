from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from redis.asyncio import Redis

from app.api.deps import CurrentUser, SettingsDep
from app.core.redis import get_redis
from app.realtime.tickets import issue_ticket
from app.schemas.common import Problem
from app.schemas.notification import RealtimeTicket

router = APIRouter(prefix="/realtime", tags=["realtime"])
PROBLEMS: dict[int | str, dict[str, object]] = {401: {"model": Problem}}


@router.post(
    "/ticket",
    response_model=RealtimeTicket,
    responses=PROBLEMS,
    summary="One-time WebSocket ticket (60 s), so the access token never appears in a URL",
)
async def create_ticket(
    user: CurrentUser, settings: SettingsDep, redis: Annotated[Redis, Depends(get_redis)]
) -> RealtimeTicket:
    ttl = settings.ws_ticket_ttl_seconds
    return RealtimeTicket(
        ticket=await issue_ticket(redis, user.id, ttl_seconds=ttl), expires_in=ttl
    )
