"""Phase 7: grants that came from share links, and the `redact` job type.

Revision ID: 0004_sharing_and_redaction
Revises: 0003_page_op_job_types
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_sharing_and_redaction"
down_revision: str | None = "0003_page_op_job_types"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

V3 = (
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
    "organize",
    "insert_pages",
    "extract_pages",
    "restore_version",
)


def upgrade() -> None:
    op.execute("ALTER TYPE job_type ADD VALUE IF NOT EXISTS 'redact'")
    op.add_column("document_permissions", sa.Column("share_link_id", sa.Uuid(), nullable=True))
    op.create_index(
        op.f("ix_document_permissions_share_link_id"), "document_permissions", ["share_link_id"]
    )
    op.create_foreign_key(
        op.f("fk_document_permissions_share_link_id_share_links"),
        "document_permissions",
        "share_links",
        ["share_link_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_document_permissions_share_link_id_share_links"),
        "document_permissions",
        type_="foreignkey",
    )
    op.drop_index(op.f("ix_document_permissions_share_link_id"), table_name="document_permissions")
    op.drop_column("document_permissions", "share_link_id")
    values = ", ".join(f"'{v}'" for v in V3)
    op.execute("DELETE FROM processing_jobs WHERE job_type::text = 'redact'")
    op.execute("ALTER TYPE job_type RENAME TO job_type_v4")
    op.execute(f"CREATE TYPE job_type AS ENUM ({values})")
    op.execute(
        "ALTER TABLE processing_jobs ALTER COLUMN job_type TYPE job_type "
        "USING job_type::text::job_type"
    )
    op.execute("DROP TYPE job_type_v4")
