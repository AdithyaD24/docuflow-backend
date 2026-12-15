"""Document grants, invitations and share links (Phase 7)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ActivityLog, DocumentPermission, ShareLink, User


class SharingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def add(self, obj: DocumentPermission | ShareLink) -> None:
        self.session.add(obj)

    async def permissions(
        self, document_id: uuid.UUID
    ) -> list[tuple[DocumentPermission, User | None]]:
        rows = await self.session.execute(
            select(DocumentPermission, User)
            .outerjoin(User, User.id == DocumentPermission.user_id)
            .where(DocumentPermission.document_id == document_id)
            .order_by(DocumentPermission.created_at)
        )
        return [(p, u) for p, u in rows.tuples()]

    async def get_permission(
        self, permission_id: uuid.UUID, *, for_update: bool = False
    ) -> DocumentPermission | None:
        return await self.session.get(DocumentPermission, permission_id, with_for_update=for_update)

    async def permission_for_user(
        self, document_id: uuid.UUID, user_id: uuid.UUID
    ) -> DocumentPermission | None:
        return await self.session.scalar(
            select(DocumentPermission)
            .where(
                DocumentPermission.document_id == document_id,
                DocumentPermission.user_id == user_id,
            )
            .with_for_update()
        )

    async def pending_invite(self, document_id: uuid.UUID, email: str) -> DocumentPermission | None:
        return await self.session.scalar(
            select(DocumentPermission).where(
                DocumentPermission.document_id == document_id,
                DocumentPermission.user_id.is_(None),
                DocumentPermission.email == email,
            )
        )

    async def delete_permission(self, permission: DocumentPermission) -> None:
        await self.session.delete(permission)

    async def claim_invitations(self, user_id: uuid.UUID, email: str) -> list[uuid.UUID]:
        """Attach pending invitations for `email` to the (verified) user. Documents already
        shared with them keep their existing grant; the duplicate invitation is dropped."""
        taken = select(DocumentPermission.document_id).where(DocumentPermission.user_id == user_id)
        await self.session.execute(
            delete(DocumentPermission).where(
                DocumentPermission.user_id.is_(None),
                DocumentPermission.email == email,
                DocumentPermission.document_id.in_(taken),
            )
        )
        result = await self.session.execute(
            update(DocumentPermission)
            .where(DocumentPermission.user_id.is_(None), DocumentPermission.email == email)
            .values(user_id=user_id, email=None)
            .returning(DocumentPermission.document_id)
        )
        return list(result.scalars())

    # ------------------------------------------------------------ links

    async def links(self, document_id: uuid.UUID) -> list[ShareLink]:
        result = await self.session.scalars(
            select(ShareLink)
            .where(ShareLink.document_id == document_id)
            .order_by(ShareLink.created_at.desc())
        )
        return list(result)

    async def get_link(self, link_id: uuid.UUID, *, for_update: bool = False) -> ShareLink | None:
        return await self.session.get(ShareLink, link_id, with_for_update=for_update)

    async def link_by_hash(self, token_hash: str) -> ShareLink | None:
        return await self.session.scalar(
            select(ShareLink).where(ShareLink.token_hash == token_hash)
        )

    async def drop_link_grants(self, link_id: uuid.UUID) -> int:
        result = await self.session.execute(
            delete(DocumentPermission).where(DocumentPermission.share_link_id == link_id)
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    # ------------------------------------------------------------ activity

    async def activity(
        self,
        *,
        document_id: uuid.UUID | None = None,
        workspace_id: uuid.UUID | None = None,
        before: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> list[tuple[ActivityLog, User | None]]:
        stmt = select(ActivityLog, User).outerjoin(User, User.id == ActivityLog.actor_id)
        if document_id is not None:
            stmt = stmt.where(ActivityLog.document_id == document_id)
        if workspace_id is not None:
            stmt = stmt.where(ActivityLog.workspace_id == workspace_id)
        if before is not None:
            at, row_id = before
            stmt = stmt.where(
                (ActivityLog.created_at < at)
                | ((ActivityLog.created_at == at) & (ActivityLog.id < row_id))
            )
        rows = await self.session.execute(
            stmt.order_by(ActivityLog.created_at.desc(), ActivityLog.id.desc()).limit(limit)
        )
        return [(a, u) for a, u in rows.tuples()]
