"""Phase 8: AcroForm fields and values; vector data for saved signatures.

Revision ID: 0005_forms_and_signatures
Revises: 0004_sharing_and_redaction
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_forms_and_signatures"
down_revision: str | None = "0004_sharing_and_redaction"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column[object]]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "form_fields",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("page_index", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("field_type", sa.Text(), nullable=False),
        sa.Column("rect", postgresql.JSONB(), nullable=False),
        sa.Column("options", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("export_value", sa.Text(), nullable=True),
        sa.Column("default_value", postgresql.JSONB(), nullable=True),
        sa.Column("read_only", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("required", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("multiline", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("max_length", sa.Integer(), nullable=True),
        *_timestamps(),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["document_versions.id"],
            name=op.f("fk_form_fields_version_id_document_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_form_fields")),
    )
    op.create_index(op.f("ix_form_fields_version_id"), "form_fields", ["version_id"])
    op.create_index(
        op.f("ix_form_fields_version_id_page_index"), "form_fields", ["version_id", "page_index"]
    )

    op.create_table(
        "form_values",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("value", postgresql.JSONB(), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        *_timestamps(),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name=op.f("fk_form_values_document_id_documents"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"],
            ["users.id"],
            name=op.f("fk_form_values_updated_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_form_values")),
        sa.UniqueConstraint("document_id", "name", name=op.f("uq_form_values_document_id_name")),
    )
    op.create_index(op.f("ix_form_values_document_id"), "form_values", ["document_id"])
    op.create_index(op.f("ix_form_values_updated_by"), "form_values", ["updated_by"])

    op.add_column("signatures", sa.Column("data", postgresql.JSONB(), nullable=True))
    op.alter_column("signatures", "storage_key", existing_type=sa.Text(), nullable=True)


def downgrade() -> None:
    # Drawn/typed signatures have no file: they can't exist under the old NOT NULL rule.
    op.execute("DELETE FROM signatures WHERE storage_key IS NULL")
    op.alter_column("signatures", "storage_key", existing_type=sa.Text(), nullable=False)
    op.drop_column("signatures", "data")
    op.drop_index(op.f("ix_form_values_updated_by"), table_name="form_values")
    op.drop_index(op.f("ix_form_values_document_id"), table_name="form_values")
    op.drop_table("form_values")
    op.drop_index(op.f("ix_form_fields_version_id_page_index"), table_name="form_fields")
    op.drop_index(op.f("ix_form_fields_version_id"), table_name="form_fields")
    op.drop_table("form_fields")
