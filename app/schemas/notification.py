"""Notification inbox (spec §7: GET /notifications, POST /notifications/read)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import Field, model_validator

from app.models import Notification
from app.schemas.common import APIModel

MAX_READ_IDS = 100


class NotificationOut(APIModel):
    id: uuid.UUID
    type: str = Field(description="e.g. comment.mention, workspace.member_added, document.failed")
    payload: dict[str, Any]
    read_at: datetime | None
    created_at: datetime

    @classmethod
    def build(cls, note: Notification) -> NotificationOut:
        return cls(
            id=note.id,
            type=note.type,
            payload=note.payload,
            read_at=note.read_at,
            created_at=note.created_at,
        )


class NotificationPage(APIModel):
    items: list[NotificationOut]
    next_cursor: str | None = None
    unread_count: int


class MarkRead(APIModel):
    """Either `ids` (at most 100) or `all: true`."""

    ids: list[uuid.UUID] | None = Field(default=None, max_length=MAX_READ_IDS)
    all: bool = False

    @model_validator(mode="after")
    def _one_of(self) -> MarkRead:
        if self.all == (self.ids is not None):
            raise ValueError("send either ids or all=true")
        return self


class UnreadCount(APIModel):
    unread_count: int


class RealtimeTicket(APIModel):
    ticket: str = Field(
        description="Pass as `/ws?ticket=…` within `expires_in` seconds; single use"
    )
    expires_in: int
