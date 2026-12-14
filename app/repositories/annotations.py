"""SQL access for annotations, comment threads, comments and mention candidates."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Annotation,
    Comment,
    CommentThread,
    Document,
    DocumentPermission,
    Notification,
    User,
    WorkspaceMember,
)
from app.repositories.documents import escape_like


class AnnotationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def add(self, obj: Annotation | CommentThread | Comment | Notification) -> None:
        self.session.add(obj)

    def add_all(self, objs: Sequence[Annotation]) -> None:
        self.session.add_all(objs)

    # ------------------------------------------------------------ annotations

    async def get(self, annotation_id: uuid.UUID, *, for_update: bool = False) -> Annotation | None:
        return await self.session.get(Annotation, annotation_id, with_for_update=for_update)

    async def list_for_version(
        self,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        *,
        page_index: int | None = None,
        changed_since: datetime | None = None,
    ) -> list[tuple[Annotation, User | None]]:
        """Live annotations, or with `changed_since` everything touched after it, tombstones
        included, so a reconnecting client can apply deletes too (spec §9)."""
        stmt = (
            select(Annotation, User)
            .outerjoin(User, User.id == Annotation.user_id)
            .where(Annotation.document_id == document_id, Annotation.version_id == version_id)
        )
        if page_index is not None:
            stmt = stmt.where(Annotation.page_index == page_index)
        if changed_since is None:
            stmt = stmt.where(Annotation.deleted_at.is_(None))
        else:
            stmt = stmt.where(
                or_(Annotation.updated_at > changed_since, Annotation.deleted_at > changed_since)
            )
        stmt = stmt.order_by(Annotation.page_index, Annotation.created_at, Annotation.id)
        return [(a, u) for a, u in (await self.session.execute(stmt)).tuples()]

    # ------------------------------------------------------------ threads & comments

    async def get_thread(
        self, thread_id: uuid.UUID, *, for_update: bool = False
    ) -> CommentThread | None:
        return await self.session.get(CommentThread, thread_id, with_for_update=for_update)

    async def list_threads(
        self, document_id: uuid.UUID, *, resolved: bool | None
    ) -> list[CommentThread]:
        stmt = select(CommentThread).where(CommentThread.document_id == document_id)
        if resolved is True:
            stmt = stmt.where(CommentThread.resolved_at.is_not(None))
        elif resolved is False:
            stmt = stmt.where(CommentThread.resolved_at.is_(None))
        result = await self.session.scalars(
            stmt.order_by(CommentThread.created_at, CommentThread.id)
        )
        return list(result)

    async def threads_for_annotations(
        self, annotation_ids: Sequence[uuid.UUID]
    ) -> list[CommentThread]:
        if not annotation_ids:
            return []
        result = await self.session.scalars(
            select(CommentThread)
            .where(CommentThread.annotation_id.in_(annotation_ids))
            .order_by(CommentThread.created_at, CommentThread.id)
        )
        return list(result)

    async def comments_for_threads(
        self, thread_ids: Sequence[uuid.UUID], *, include_deleted: bool = True
    ) -> list[tuple[Comment, User | None]]:
        if not thread_ids:
            return []
        stmt = (
            select(Comment, User)
            .outerjoin(User, User.id == Comment.user_id)
            .where(Comment.thread_id.in_(thread_ids))
        )
        if not include_deleted:
            stmt = stmt.where(Comment.deleted_at.is_(None))
        stmt = stmt.order_by(Comment.created_at, Comment.id)
        return [(c, u) for c, u in (await self.session.execute(stmt)).tuples()]

    async def get_comment(
        self, comment_id: uuid.UUID, *, for_update: bool = False
    ) -> Comment | None:
        return await self.session.get(Comment, comment_id, with_for_update=for_update)

    # ------------------------------------------------------------ people

    async def get_user(self, user_id: uuid.UUID) -> User | None:
        return await self.session.get(User, user_id)

    async def mentionable(
        self, document: Document, *, q: str | None, now: datetime, limit: int
    ) -> list[User]:
        """Active people who can open the document: workspace members and explicit shares."""
        members = select(WorkspaceMember.user_id).where(
            WorkspaceMember.workspace_id == document.workspace_id
        )
        shared = select(DocumentPermission.user_id).where(
            DocumentPermission.document_id == document.id,
            DocumentPermission.user_id.is_not(None),
            or_(DocumentPermission.expires_at.is_(None), DocumentPermission.expires_at > now),
        )
        stmt = select(User).where(
            User.is_active.is_(True), or_(User.id.in_(members), User.id.in_(shared))
        )
        if q:
            pattern = f"%{escape_like(q)}%"
            stmt = stmt.where(
                or_(User.name.ilike(pattern, escape="\\"), User.email.ilike(pattern, escape="\\"))
            )
        result = await self.session.scalars(
            stmt.order_by(func.lower(User.name), User.id).limit(limit)
        )
        return list(result)
