"""Load a subject's grants on a resource from the database (one query each).

The decision itself is made by `app.permissions.policy.can`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Document, DocumentPermission, WorkspaceMember
from app.models.enums import ShareLinkRole
from app.permissions.policy import DocumentGrants, WorkspaceGrants


async def load_workspace_grants(
    session: AsyncSession, *, user_id: uuid.UUID, workspace_id: uuid.UUID
) -> WorkspaceGrants:
    role = await session.scalar(
        select(WorkspaceMember.role).where(
            WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id
        )
    )
    return WorkspaceGrants(role=role)


async def load_document_grants(
    session: AsyncSession,
    *,
    user_id: uuid.UUID | None,
    document_id: uuid.UUID,
    share_link_role: ShareLinkRole | None = None,
    include_deleted: bool = False,
) -> DocumentGrants:
    """Grants for a (possibly anonymous) subject. `share_link_role` comes from an already
    validated share-link token (Phase 7). Deleted documents grant nothing unless asked."""
    now = datetime.now(UTC)
    member = WorkspaceMember.__table__.alias("m")
    perm = DocumentPermission.__table__.alias("p")
    stmt = (
        select(Document.owner_id, member.c.role, perm.c.permission)
        .select_from(Document)
        .outerjoin(
            member,
            and_(member.c.workspace_id == Document.workspace_id, member.c.user_id == user_id),
        )
        .outerjoin(
            perm,
            and_(
                perm.c.document_id == Document.id,
                perm.c.user_id == user_id,
                or_(perm.c.expires_at.is_(None), perm.c.expires_at > now),
            ),
        )
        .where(Document.id == document_id)
    )
    if not include_deleted:
        stmt = stmt.where(Document.deleted_at.is_(None))
    row = (await session.execute(stmt)).first()
    if row is None:
        return DocumentGrants()
    owner_id, workspace_role, document_role = row
    return DocumentGrants(
        is_owner=user_id is not None and owner_id == user_id,
        workspace_role=workspace_role if user_id is not None else None,
        document_role=document_role if user_id is not None else None,
        share_link_role=share_link_role,
    )
