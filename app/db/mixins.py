"""Column mixins shared by every table (spec §6 conventions)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.uuid7 import uuid7


class UUIDPrimaryKeyMixin:
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid7)


def utcnow() -> datetime:
    return datetime.now(UTC)


class TimestampMixin:
    """Timestamps are computed in Python *and* defaulted in the database.

    Python-side values mean the ORM always knows them after INSERT/UPDATE. A server-side
    `onupdate` would expire the attribute and force a lazy load on next access, which raises
    `MissingGreenlet` under asyncio (found by the Phase 2 integration tests). The
    `server_default` keeps raw-SQL inserts valid.
    """

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
        nullable=False,
    )


class SoftDeleteMixin:
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None
