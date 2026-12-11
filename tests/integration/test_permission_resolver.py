"""`load_document_grants` / `load_workspace_grants` against real rows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.uuid7 import uuid7
from app.models import Document, DocumentPermission, User, Workspace, WorkspaceMember
from app.models.enums import DocumentRole, ShareLinkRole, WorkspaceRole
from app.permissions import Action, can
from app.permissions.resolver import load_document_grants, load_workspace_grants

pytestmark = pytest.mark.integration


def _user(name: str) -> User:
    return User(id=uuid7(), email=f"{name}@example.com", name=name, password_hash="x")


async def test_document_grants(db: AsyncSession) -> None:
    owner, member, guest, expired, stranger = (
        _user(n) for n in ("owner", "member", "guest", "expired", "stranger")
    )
    db.add_all([owner, member, guest, expired, stranger])
    await db.flush()
    ws = Workspace(id=uuid7(), name="W", owner_id=owner.id)
    db.add(ws)
    await db.flush()
    db.add_all(
        [
            WorkspaceMember(workspace_id=ws.id, user_id=owner.id, role=WorkspaceRole.OWNER),
            WorkspaceMember(workspace_id=ws.id, user_id=member.id, role=WorkspaceRole.VIEWER),
        ]
    )
    doc = Document(id=uuid7(), workspace_id=ws.id, owner_id=owner.id, name="contract.pdf")
    db.add(doc)
    await db.flush()
    db.add_all(
        [
            DocumentPermission(
                id=uuid7(),
                document_id=doc.id,
                user_id=guest.id,
                permission=DocumentRole.COMMENTER,
                granted_by=owner.id,
            ),
            DocumentPermission(
                id=uuid7(),
                document_id=doc.id,
                user_id=expired.id,
                permission=DocumentRole.EDITOR,
                granted_by=owner.id,
                expires_at=datetime.now(UTC) - timedelta(days=1),
            ),
        ]
    )
    await db.flush()

    async def grants(user: User | None, **kw: object):  # type: ignore[no-untyped-def]
        return await load_document_grants(
            db,
            user_id=user.id if user else None,
            document_id=doc.id,
            **kw,  # type: ignore[arg-type]
        )

    assert can(await grants(owner), Action.DOCUMENT_DELETE)
    g = await grants(member)
    assert can(g, Action.DOCUMENT_READ) and not can(g, Action.DOCUMENT_ANNOTATE)
    g = await grants(guest)
    assert can(g, Action.DOCUMENT_ANNOTATE) and not can(g, Action.DOCUMENT_EDIT)
    assert not can(await grants(expired), Action.DOCUMENT_READ)  # expired grant ignored
    assert not can(await grants(stranger), Action.DOCUMENT_READ)
    anon = await grants(None, share_link_role=ShareLinkRole.VIEWER)
    assert can(anon, Action.DOCUMENT_READ) and not can(anon, Action.DOCUMENT_COMMENT)

    doc.deleted_at = datetime.now(UTC)
    await db.flush()
    assert not can(await grants(owner), Action.DOCUMENT_READ)
    assert can(await grants(owner, include_deleted=True), Action.DOCUMENT_READ)

    wg = await load_workspace_grants(db, user_id=member.id, workspace_id=ws.id)
    assert wg.role is WorkspaceRole.VIEWER
    wg = await load_workspace_grants(db, user_id=stranger.id, workspace_id=ws.id)
    assert wg.role is None
