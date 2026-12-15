"""Schema-level checks that don't need a database."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.models import Base

SPEC_TABLES = {
    "users",
    "refresh_tokens",
    "workspaces",
    "workspace_members",
    "folders",
    "documents",
    "document_versions",
    "document_pages",
    "document_permissions",
    "share_links",
    "annotations",
    "comment_threads",
    "comments",
    "signatures",
    "processing_jobs",
    "doc_chunks",
    "ai_conversations",
    "ai_messages",
    "activity_logs",
    "notifications",
}
# Tables added beyond the spec's data model, each with a decision record.
EXTRA_TABLES = {
    "form_fields",  # D-062
    "form_values",  # D-062
}


def test_every_spec_table_is_modelled() -> None:
    assert set(Base.metadata.tables) == SPEC_TABLES | EXTRA_TABLES


def test_ddl_compiles_for_postgres() -> None:
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    for table in Base.metadata.sorted_tables:
        str(CreateTable(table).compile(dialect=dialect))
        for index in table.indexes:
            str(CreateIndex(index).compile(dialect=dialect))


def test_conventions_timestamps_and_uuid_pk() -> None:
    for name, table in Base.metadata.tables.items():
        assert {"created_at", "updated_at"} <= set(table.c.keys()), name
        if name != "workspace_members":  # composite PK by design
            assert [c.name for c in table.primary_key] == ["id"], name


def test_every_fk_has_explicit_ondelete_and_index() -> None:
    for table in Base.metadata.tables.values():
        indexed_leading = {
            next(iter(ix.columns)).name for ix in table.indexes if list(ix.columns)
        } | {next(iter(table.primary_key.columns)).name}
        indexed_leading |= {
            next(iter(uc.columns)).name
            for uc in table.constraints
            if isinstance(uc, UniqueConstraint)
        }
        for fk in table.foreign_key_constraints:
            assert fk.ondelete, f"{table.name}.{fk.column_keys} missing ON DELETE"
            col = fk.column_keys[0]
            assert col in indexed_leading, f"{table.name}.{col} FK is not index-leading"


def test_search_indexes_present() -> None:
    names = {ix.name for t in Base.metadata.tables.values() for ix in t.indexes}
    assert {
        "ix_documents_name_trgm",
        "ix_document_pages_text_tsv",
        "ix_doc_chunks_embedding_hnsw",
    } <= names


def test_migration_covers_every_table() -> None:
    versions = Path(__file__).parents[2] / "alembic" / "versions"
    src = "\n".join(p.read_text() for p in versions.glob("*.py"))
    for table in SPEC_TABLES:
        assert f'"{table}"' in src, table


def test_timestamps_are_known_to_the_orm_after_writes() -> None:
    """Guard against server-side onupdate, which breaks async attribute access."""
    for name, table in Base.metadata.tables.items():
        for col in ("created_at", "updated_at"):
            c = table.c[col]
            assert c.default is not None and c.default.is_callable, f"{name}.{col}"
        assert table.c.updated_at.onupdate is not None, name
        assert table.c.updated_at.onupdate.is_callable, name
