from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest

# Must be set before any app module reads settings.
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("LOG_JSON", "false")
os.environ.setdefault("LOG_LEVEL", "WARNING")
os.environ.setdefault("CELERY_TASK_ALWAYS_EAGER", "true")
os.environ.setdefault("AUTH_RATE_LIMIT_PER_MINUTE", "1000")  # one test pins it to 5
if os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]

import httpx
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI

from app.api import deps
from app.core.config import Settings, get_settings
from app.core.ratelimit import SlidingWindowRateLimiter
from app.main import create_app
from app.services.auth import AuthService
from app.services.workspaces import WorkspaceService
from tests.fakes import (
    FakeDB,
    FakeMailer,
    FakeRefreshTokenRepository,
    FakeUnitOfWork,
    FakeUserRepository,
    FakeWorkspaceRepository,
)

PASSWORD = "correct horse battery"


@pytest.fixture
def settings() -> Settings:
    return get_settings()


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ------------------------------------------------------------------ fake-backed app


@dataclass
class FakeWorld:
    db: FakeDB
    mailer: FakeMailer
    redis: FakeAsyncRedis

    def auth_service(self, settings: Settings) -> AuthService:
        return AuthService(
            settings=settings,
            uow=FakeUnitOfWork(self.db),
            users=FakeUserRepository(self.db),
            refresh_tokens=FakeRefreshTokenRepository(self.db),
            workspaces=FakeWorkspaceRepository(self.db),
            mailer=self.mailer,
        )

    def workspace_service(self) -> WorkspaceService:
        return WorkspaceService(
            uow=FakeUnitOfWork(self.db),
            workspaces=FakeWorkspaceRepository(self.db),
            users=FakeUserRepository(self.db),
        )


@pytest.fixture
def world() -> FakeWorld:
    return FakeWorld(db=FakeDB(), mailer=FakeMailer(), redis=FakeAsyncRedis(decode_responses=True))


@pytest.fixture
async def api(
    app: FastAPI, settings: Settings, world: FakeWorld
) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client against the real app, with repositories, mail and Redis replaced by fakes."""
    app.dependency_overrides[deps.get_auth_service] = lambda: world.auth_service(settings)
    app.dependency_overrides[deps.get_workspace_service] = world.workspace_service
    app.dependency_overrides[deps.get_rate_limiter] = lambda: SlidingWindowRateLimiter(world.redis)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()
