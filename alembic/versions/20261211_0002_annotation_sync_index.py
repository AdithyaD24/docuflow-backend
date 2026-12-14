"""Index for annotation resync (`GET /documents/{id}/annotations?since=`, spec §9).

Revision ID: 0002_annotation_sync_index
Revises: 0001_initial
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_annotation_sync_index"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_annotations_document_id_updated_at",
        "annotations",
        ["document_id", "updated_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_annotations_document_id_updated_at", table_name="annotations")
