"""SQLAlchemy implementations of the repository contracts."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import RefreshToken, User, Workspace, WorkspaceMember
from app.models.enums import WorkspaceRole


class SqlUnitOfWork:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def flush(self) -> None:
        await self.session.flush()

    async def commit(self) -> None:
        await self.session.commit()

    async def rollback(self) -> None:
        await self.session.rollback()


class SqlUserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, user_id: uuid.UUID) -> User | None:
        return await self.session.get(User, user_id)

    async def get_by_email(self, email: str) -> User | None:
        # users.email is CITEXT, so this comparison is case-insensitive in the database.
        return await self.session.scalar(select(User).where(User.email == email))

    async def add(self, user: User) -> None:
        self.session.add(user)


class SqlRefreshTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, token: RefreshToken) -> None:
        self.session.add(token)

    async def get_by_hash_for_update(self, token_hash: str) -> RefreshToken | None:
        # Row lock serialises concurrent refreshes of the same token.
        return await self.session.scalar(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash).with_for_update()
        )

    async def revoke_family(self, family_id: uuid.UUID, at: datetime) -> int:
        result = await self.session.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=at)
            .execution_options(synchronize_session="fetch")
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def revoke_all_for_user(self, user_id: uuid.UUID, at: datetime) -> int:
        result = await self.session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=at)
            .execution_options(synchronize_session="fetch")
        )
        return int(getattr(result, "rowcount", 0) or 0)


class SqlWorkspaceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, workspace: Workspace) -> None:
        self.session.add(workspace)

    async def get(self, workspace_id: uuid.UUID) -> Workspace | None:
        return await self.session.get(Workspace, workspace_id)

    async def add_member(self, member: WorkspaceMember) -> None:
        self.session.add(member)

    async def get_member(
        self, workspace_id: uuid.UUID, user_id: uuid.UUID
    ) -> WorkspaceMember | None:
        return await self.session.get(WorkspaceMember, (workspace_id, user_id))

    async def remove_member(self, member: WorkspaceMember) -> None:
        await self.session.delete(member)

    async def list_for_user(
        self, user_id: uuid.UUID, *, limit: int, after: uuid.UUID | None
    ) -> list[tuple[Workspace, WorkspaceRole]]:
        stmt = (
            select(Workspace, WorkspaceMember.role)
            .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
            .where(WorkspaceMember.user_id == user_id)
            .order_by(Workspace.id)
            .limit(limit)
        )
        if after is not None:
            stmt = stmt.where(Workspace.id > after)
        rows = await self.session.execute(stmt)
        return [(ws, role) for ws, role in rows.tuples()]

    async def list_members(
        self, workspace_id: uuid.UUID, *, limit: int, after: uuid.UUID | None
    ) -> list[tuple[WorkspaceMember, User]]:
        stmt = (
            select(WorkspaceMember, User)
            .join(User, User.id == WorkspaceMember.user_id)
            .where(WorkspaceMember.workspace_id == workspace_id)
            .order_by(User.id)
            .limit(limit)
        )
        if after is not None:
            stmt = stmt.where(User.id > after)
        rows = await self.session.execute(stmt)
        return [(m, u) for m, u in rows.tuples()]
