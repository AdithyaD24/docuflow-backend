"""Upgrade → downgrade → upgrade against a real Postgres: every migration must be reversible."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app.models import Base

pytestmark = pytest.mark.integration

ROOT = Path(__file__).parents[2]


@pytest.fixture
def alembic_cfg() -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", os.environ["TEST_DATABASE_URL"])
    return cfg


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
