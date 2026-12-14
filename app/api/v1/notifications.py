from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import CurrentUser, LimitDep, NotificationServiceDep
from app.schemas.common import Problem
from app.schemas.notification import MarkRead, NotificationOut, NotificationPage, UnreadCount

router = APIRouter(prefix="/notifications", tags=["notifications"])
PROBLEMS: dict[int | str, dict[str, object]] = {s: {"model": Problem} for s in (400, 401, 422)}


@router.get("", response_model=NotificationPage, responses=PROBLEMS, summary="My notifications")
async def list_notifications(
    user: CurrentUser,
    svc: NotificationServiceDep,
    limit: LimitDep,
    cursor: str | None = None,
    unread: bool = False,
) -> NotificationPage:
    inbox = await svc.list(user, unread_only=unread, limit=limit, cursor=cursor)
    return NotificationPage(
        items=[NotificationOut.build(n) for n in inbox.items],
        next_cursor=inbox.next_cursor,
        unread_count=inbox.unread_count,
    )


@router.post(
    "/read", response_model=UnreadCount, responses=PROBLEMS, summary="Mark notifications read"
)
async def mark_read(body: MarkRead, user: CurrentUser, svc: NotificationServiceDep) -> UnreadCount:
    return UnreadCount(unread_count=await svc.mark_read(user, None if body.all else body.ids))
