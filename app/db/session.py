"""Engines and sessions.

* API / realtime: async engine + `AsyncSession` per request (`get_db_session` dependency).
* Celery workers: sync engine + `Session` (workers are sync processes; see DECISIONS.md).

Both use the psycopg 3 driver, so a single `DATABASE_URL` (`postgresql+psycopg://`) serves both.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings


@lru_cache
def get_async_engine() -> AsyncEngine:
    s = get_settings()
    return create_async_engine(
        s.database_url_str,
        pool_size=s.database_pool_size,
        max_overflow=s.database_max_overflow,
        pool_pre_ping=True,
        echo=s.database_echo,
    )


@lru_cache
def get_async_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_async_engine(), expire_on_commit=False, autoflush=False)


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency. Commits on success, rolls back on any exception."""
    async with get_async_sessionmaker()() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


@lru_cache
def get_sync_engine() -> Engine:
    s = get_settings()
    return create_engine(
        s.database_url_str,
        pool_size=s.database_pool_size,
        max_overflow=s.database_max_overflow,
        pool_pre_ping=True,
        echo=s.database_echo,
    )


@contextmanager
def sync_session() -> Iterator[Session]:
    """Unit-of-work for Celery tasks."""
    factory = sessionmaker(get_sync_engine(), expire_on_commit=False, autoflush=False)
    with factory() as session:
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise


async def dispose_engines() -> None:
    if get_async_engine.cache_info().currsize:
        await get_async_engine().dispose()
        get_async_engine.cache_clear()
        get_async_sessionmaker.cache_clear()
    if get_sync_engine.cache_info().currsize:
        get_sync_engine().dispose()
        get_sync_engine.cache_clear()
