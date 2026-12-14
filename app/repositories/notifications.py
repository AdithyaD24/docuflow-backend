"""In-app notifications (spec §6: `notifications(id, user_id, type, payload, read_at, …)`)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Notification


class SqlNotificationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, note: Notification) -> None:
        self.session.add(note)

    async def list_for_user(
        self,
        user_id: uuid.UUID,
        *,
        unread_only: bool,
        limit: int,
        before: uuid.UUID | None,
    ) -> Sequence[Notification]:
        """Newest first. Ids are UUIDv7 (time ordered), so they double as the keyset."""
        q = select(Notification).where(Notification.user_id == user_id)
        if unread_only:
            q = q.where(Notification.read_at.is_(None))
        if before is not None:
            q = q.where(Notification.id < before)
        rows = await self.session.scalars(q.order_by(Notification.id.desc()).limit(limit))
        return rows.all()

    async def unread_count(self, user_id: uuid.UUID) -> int:
        count = await self.session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.user_id == user_id, Notification.read_at.is_(None))
        )
        return int(count or 0)

    async def mark_read(
        self, user_id: uuid.UUID, ids: Sequence[uuid.UUID] | None, at: datetime
    ) -> int:
        """Mark the user's own notifications read (all of them when `ids` is None). Other
        users' ids are silently ignored: the WHERE clause scopes everything to `user_id`."""
        q = update(Notification).where(
            Notification.user_id == user_id, Notification.read_at.is_(None)
        )
        if ids is not None:
            q = q.where(Notification.id.in_(list(ids)))
        result = await self.session.execute(q.values(read_at=at))
        return int(getattr(result, "rowcount", 0) or 0)
