"""Upgrade → downgrade → upgrade against a real Postgres: every migration must be reversible."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app.db.session import dispose_engines
from app.models import Base

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
async def fresh_pools() -> AsyncIterator[None]:
    """The schema is dropped and recreated here, so pooled connections would keep prepared
    plans for the old tables ("cached plan must not change result type") in later tests."""
    yield
    await dispose_engines()


def test_upgrade_downgrade_roundtrip(alembic_cfg: Config) -> None:
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    command.downgrade(alembic_cfg, "base")
    command.upgrade(alembic_cfg, "head")
    assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())

    command.downgrade(alembic_cfg, "base")
    assert inspect(engine).get_table_names() == ["alembic_version"]
    with engine.connect() as conn:
        types = conn.execute(text("SELECT typname FROM pg_type WHERE typtype = 'e'")).scalars()
        assert list(types) == []

    command.upgrade(alembic_cfg, "head")
    engine.dispose()


def test_generated_tsvector_column(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    with engine.begin() as conn:
        tsv = conn.execute(
            text("SELECT to_tsvector('simple', 'Quarterly invoice total')::text")
        ).scalar_one()
    assert "invoic" in tsv or "invoice" in tsv
    engine.dispose()
