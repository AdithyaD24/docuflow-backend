"""AcroForm fields (per version, read from the file by the worker) and filled values (per
document, so they survive new versions while the field names stay the same). Phase 8.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Boolean, ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class FormField(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One widget. A radio group is several rows that share `name`."""

    __tablename__ = "form_fields"
    __table_args__ = (Index(None, "version_id", "page_index"),)

    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("document_versions.id", ondelete="CASCADE"), index=True, nullable=False
    )
    page_index: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    field_type: Mapped[str] = mapped_column(Text, nullable=False)
    rect: Mapped[list[float]] = mapped_column(JSONB, nullable=False)  # PDF user space
    options: Mapped[list[str]] = mapped_column(JSONB, server_default="[]", nullable=False)
    export_value: Mapped[str | None] = mapped_column(Text)
    default_value: Mapped[Any] = mapped_column(JSONB)
    read_only: Mapped[bool] = mapped_column(Boolean, server_default="false", nullable=False)
    required: Mapped[bool] = mapped_column(Boolean, server_default="false", nullable=False)
    multiline: Mapped[bool] = mapped_column(Boolean, server_default="false", nullable=False)
    max_length: Mapped[int | None] = mapped_column(Integer)


class FormValue(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "form_values"
    __table_args__ = (UniqueConstraint("document_id", "name"),)

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[Any] = mapped_column(JSONB)  # str | bool | null
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
