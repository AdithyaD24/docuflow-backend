"""Integration tests run against real services. Point them at an instance with
TEST_DATABASE_URL (CI uses service containers; locally `make test-integration` after `make dev`).
The root conftest routes DATABASE_URL to the same database."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.core.config import Settings
from app.core.ratelimit import SlidingWindowRateLimiter
from app.db.session import get_async_engine, get_async_sessionmaker
from app.models import Base
from app.repositories.sharing import SharingRepository
from app.repositories.sql import (
    SqlRefreshTokenRepository,
    SqlUnitOfWork,
    SqlUserRepository,
    SqlWorkspaceRepository,
)
from app.services.auth import AuthService
from app.storage.bootstrap import ensure_bucket
from tests.fakes import FakeMailer
from tests.integration.world import DocsWorld, RecordingDispatcher, RecordingEvents

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
ROOT = Path(__file__).parents[2]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if TEST_DATABASE_URL:
        return
    skip = pytest.mark.skip(reason="TEST_DATABASE_URL not set")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def alembic_cfg() -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL or "")
    return cfg


@pytest.fixture(scope="session")
def migrated(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "head")


@pytest.fixture
async def db(migrated: None) -> AsyncIterator[AsyncSession]:
    async with get_async_sessionmaker()() as session:
        yield session
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    async with get_async_engine().begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} CASCADE"))


@pytest.fixture
async def sql_api(
    db: AsyncSession, app: FastAPI, settings: Settings
) -> AsyncIterator[tuple[httpx.AsyncClient, FakeMailer]]:
    """The real app on a real database; only email and Redis are faked."""
    mailer = FakeMailer()

    def auth_service(session: deps.DBSession) -> AuthService:
        return AuthService(
            settings=settings,
            uow=SqlUnitOfWork(session),
            users=SqlUserRepository(session),
            refresh_tokens=SqlRefreshTokenRepository(session),
            workspaces=SqlWorkspaceRepository(session),
            mailer=mailer,
            invitations=SharingRepository(session),
        )

    redis = FakeAsyncRedis(decode_responses=True)
    app.dependency_overrides[deps.get_auth_service] = auth_service
    app.dependency_overrides[deps.get_rate_limiter] = lambda: SlidingWindowRateLimiter(redis)
    app.dependency_overrides[deps.get_mailer] = lambda: mailer
    # A factory, not the class: FastAPI would read the dataclass fields as request parameters.
    app.dependency_overrides[deps.get_event_publisher] = lambda: RecordingEvents()  # noqa: PLW0108
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, mailer
    app.dependency_overrides.clear()


@pytest.fixture(scope="session")
def bucket() -> None:
    ensure_bucket(attempts=5)


@pytest.fixture
async def world(
    sql_api: tuple[httpx.AsyncClient, FakeMailer],
    app: FastAPI,
    bucket: None,
    tmp_path: Path,
    db: AsyncSession,
) -> DocsWorld:
    dispatcher = RecordingDispatcher()
    events = RecordingEvents()
    app.dependency_overrides[deps.get_dispatcher] = lambda: dispatcher
    app.dependency_overrides[deps.get_event_publisher] = lambda: events
    return DocsWorld(sql_api[0], dispatcher, tmp_path, db, events)
