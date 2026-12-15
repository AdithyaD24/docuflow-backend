from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, Text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import SoftDeleteMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import AnnotationType, SignatureKind, pg_enum


class Annotation(UUIDPrimaryKeyMixin, TimestampMixin, SoftDeleteMixin, Base):
    """Annotation layer, stored apart from the immutable PDF (spec §2).

    `geometry` holds rects / quads / paths in PDF user-space points, origin bottom-left.
    `rev` guards last-writer-wins updates via If-Match (spec §9).
    """

    __tablename__ = "annotations"
    __table_args__ = (
        Index(None, "document_id", "page_index"),
        Index("ix_annotations_document_id_updated_at", "document_id", "updated_at"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("document_versions.id", ondelete="CASCADE"), index=True, nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    page_index: Mapped[int] = mapped_column(Integer, nullable=False)
    type: Mapped[AnnotationType] = mapped_column(
        pg_enum(AnnotationType, "annotation_type"), nullable=False
    )
    geometry: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    style: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    content: Mapped[str | None] = mapped_column(Text)
    rev: Mapped[int] = mapped_column(Integer, server_default="1", nullable=False)


class CommentThread(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "comment_threads"

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True, nullable=False
    )
    annotation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("annotations.id", ondelete="SET NULL"), index=True
    )
    page_index: Mapped[int | None] = mapped_column(Integer)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )


class Comment(UUIDPrimaryKeyMixin, TimestampMixin, SoftDeleteMixin, Base):
    __tablename__ = "comments"

    thread_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("comment_threads.id", ondelete="CASCADE"), index=True, nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)
    mentions: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), server_default="{}", nullable=False
    )
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Signature(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "signatures"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    kind: Mapped[SignatureKind] = mapped_column(
        pg_enum(SignatureKind, "signature_kind"), nullable=False
    )
    # Image signatures live in object storage; drawn and typed ones are small vector data.
    storage_key: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
