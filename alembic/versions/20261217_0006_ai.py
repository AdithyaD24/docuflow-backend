"""Phase 9: AI redaction-suggestion jobs; full-text index over AI chunks.

Revision ID: 0006_ai
Revises: 0005_forms_and_signatures
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006_ai"
down_revision: str | None = "0005_forms_and_signatures"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# job_type as of 0004/0005 (restored on downgrade).
V5 = (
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
    "redact",
)

FTS_INDEX = "ix_doc_chunks_content_fts"


def upgrade() -> None:
    op.execute("ALTER TYPE job_type ADD VALUE IF NOT EXISTS 'ai_redaction'")
    op.execute(
        f"CREATE INDEX {FTS_INDEX} ON doc_chunks "
        "USING gin (to_tsvector('simple'::regconfig, content))"
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {FTS_INDEX}")
    values = ", ".join(f"'{v}'" for v in V5)
    op.execute("DELETE FROM processing_jobs WHERE job_type::text = 'ai_redaction'")
    op.execute("ALTER TYPE job_type RENAME TO job_type_v6")
    op.execute(f"CREATE TYPE job_type AS ENUM ({values})")
    op.execute(
        "ALTER TABLE processing_jobs ALTER COLUMN job_type TYPE job_type "
        "USING job_type::text::job_type"
    )
    op.execute("DROP TYPE job_type_v6")
