"""Job types for page operations and version restore (Phase 6).

Revision ID: 0003_page_op_job_types
Revises: 0002_annotation_sync_index
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003_page_op_job_types"
down_revision: str | None = "0002_annotation_sync_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW = ("organize", "insert_pages", "extract_pages", "restore_version")
OLD = (
    "ingest",
    "thumbnail",
    "extract_text",
    "ocr",
    "merge",
    "split",
    "rotate",
    "reorder",
    "delete_pages",
    "flatten_export",
    "compress",
    "ai_index",
    "ai_summarize",
    "ai_extract",
)


def upgrade() -> None:
    for value in NEW:
        op.execute(f"ALTER TYPE job_type ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    # Postgres can't drop enum values: rebuild the type without them. Jobs of the new types
    # are history only, so they go first.
    new = ", ".join(f"'{v}'" for v in NEW)
    old = ", ".join(f"'{v}'" for v in OLD)
    op.execute(f"DELETE FROM processing_jobs WHERE job_type::text IN ({new})")
    op.execute("ALTER TYPE job_type RENAME TO job_type_v3")
    op.execute(f"CREATE TYPE job_type AS ENUM ({old})")
    op.execute(
        "ALTER TABLE processing_jobs ALTER COLUMN job_type TYPE job_type "
        "USING job_type::text::job_type"
    )
    op.execute("DROP TYPE job_type_v3")
