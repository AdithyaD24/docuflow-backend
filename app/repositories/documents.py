"""SQL access for documents, versions, pages, folders, jobs and the activity log.

Permission filtering for lists happens in SQL (spec §13), never by post-filtering in Python.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import ColumnElement, and_, exists, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.uuid7 import uuid7
from app.models import (
    ActivityLog,
    Document,
    DocumentPage,
    DocumentPermission,
    DocumentVersion,
    Folder,
    ProcessingJob,
    WorkspaceMember,
)
from app.models.enums import DocumentStatus, JobStatus, JobType

SortKey = Literal["-updated_at", "updated_at", "-created_at", "created_at", "name", "-name"]


@dataclass(frozen=True, slots=True)
class DocumentFilter:
    workspace_id: uuid.UUID | None = None
    folder_id: uuid.UUID | None = None
    root_only: bool = False
    status: DocumentStatus | None = None
    q: str | None = None
    trashed: bool = False


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def accessible_documents(user_id: uuid.UUID, now: datetime) -> ColumnElement[bool]:
    """Documents in a workspace the user belongs to, or explicitly shared with them."""
    member_of = select(WorkspaceMember.workspace_id).where(WorkspaceMember.user_id == user_id)
    shared = exists().where(
        DocumentPermission.document_id == Document.id,
        DocumentPermission.user_id == user_id,
        or_(DocumentPermission.expires_at.is_(None), DocumentPermission.expires_at > now),
    )
    return or_(Document.workspace_id.in_(member_of), shared)


class DocumentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, obj: Document | DocumentVersion | Folder | ProcessingJob) -> None:
        self.session.add(obj)

    async def get(self, document_id: uuid.UUID, *, for_update: bool = False) -> Document | None:
        return await self.session.get(Document, document_id, with_for_update=for_update)

    async def lock_current_version(self, document_id: uuid.UUID) -> uuid.UUID | None:
        """The current version id, read under a shared row lock: waits for a page operation
        that is switching versions to commit, then returns the new one."""
        return await self.session.scalar(
            select(Document.current_version_id)
            .where(Document.id == document_id)
            .with_for_update(read=True)
        )

    async def list_accessible(
        self,
        user_id: uuid.UUID,
        flt: DocumentFilter,
        *,
        now: datetime,
        sort: SortKey,
        limit: int,
        after: list[str] | None,
    ) -> list[Document]:
        stmt = select(Document).where(accessible_documents(user_id, now))
        stmt = stmt.where(
            Document.deleted_at.is_not(None) if flt.trashed else Document.deleted_at.is_(None)
        )
        if flt.workspace_id:
            stmt = stmt.where(Document.workspace_id == flt.workspace_id)
        if flt.root_only:
            stmt = stmt.where(Document.folder_id.is_(None))
        elif flt.folder_id:
            stmt = stmt.where(Document.folder_id == flt.folder_id)
        if flt.status:
            stmt = stmt.where(Document.status == flt.status)
        if flt.q:
            stmt = stmt.where(Document.name.ilike(f"%{escape_like(flt.q)}%", escape="\\"))

        desc = sort.startswith("-")
        column = {
            "updated_at": Document.updated_at,
            "created_at": Document.created_at,
            "name": Document.name,
        }[sort.lstrip("-")]
        if after is not None:
            value: Any = after[0] if column is Document.name else datetime.fromisoformat(after[0])
            key = tuple_(column, Document.id)
            bound = tuple_(value, uuid.UUID(after[1]))
            stmt = stmt.where(key < bound if desc else key > bound)
        order = (column.desc(), Document.id.desc()) if desc else (column.asc(), Document.id.asc())
        result = await self.session.scalars(stmt.order_by(*order).limit(limit))
        return list(result)

    async def get_version(self, version_id: uuid.UUID) -> DocumentVersion | None:
        return await self.session.get(DocumentVersion, version_id)

    async def get_version_by_number(
        self, document_id: uuid.UUID, number: int
    ) -> DocumentVersion | None:
        return await self.session.scalar(
            select(DocumentVersion).where(
                DocumentVersion.document_id == document_id,
                DocumentVersion.version_number == number,
            )
        )

    async def list_versions(self, document_id: uuid.UUID) -> list[DocumentVersion]:
        result = await self.session.scalars(
            select(DocumentVersion)
            .where(DocumentVersion.document_id == document_id)
            .order_by(DocumentVersion.version_number.desc())
        )
        return list(result)

    async def list_pages(self, version_id: uuid.UUID) -> list[DocumentPage]:
        result = await self.session.scalars(
            select(DocumentPage)
            .where(DocumentPage.version_id == version_id)
            .order_by(DocumentPage.page_index)
        )
        return list(result)

    async def get_page(self, version_id: uuid.UUID, page_index: int) -> DocumentPage | None:
        return await self.session.scalar(
            select(DocumentPage).where(
                DocumentPage.version_id == version_id, DocumentPage.page_index == page_index
            )
        )

    # ------------------------------------------------------------ jobs

    async def get_job(self, job_id: uuid.UUID, *, for_update: bool = False) -> ProcessingJob | None:
        return await self.session.get(ProcessingJob, job_id, with_for_update=for_update)

    async def find_job_by_idempotency_key(
        self, user_id: uuid.UUID, key: str
    ) -> ProcessingJob | None:
        return await self.session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.user_id == user_id, ProcessingJob.idempotency_key == key
            )
        )

    async def latest_ingest_job(self, document_id: uuid.UUID) -> ProcessingJob | None:
        return await self.session.scalar(
            select(ProcessingJob)
            .where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == JobType.INGEST,
            )
            .order_by(ProcessingJob.created_at.desc())
            .limit(1)
        )

    async def active_job(
        self, document_id: uuid.UUID, job_types: frozenset[JobType]
    ) -> ProcessingJob | None:
        """A queued or running job of these types on the document, if any."""
        return await self.session.scalar(
            select(ProcessingJob)
            .where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type.in_(job_types),
                ProcessingJob.status.in_((JobStatus.QUEUED, JobStatus.RUNNING)),
            )
            .limit(1)
        )

    # ------------------------------------------------------------ folders

    async def get_folder(self, folder_id: uuid.UUID) -> Folder | None:
        return await self.session.get(Folder, folder_id)

    async def list_folders(
        self, workspace_id: uuid.UUID, parent_id: uuid.UUID | None
    ) -> list[Folder]:
        parent = Folder.parent_id.is_(None) if parent_id is None else Folder.parent_id == parent_id
        result = await self.session.scalars(
            select(Folder)
            .where(Folder.workspace_id == workspace_id, parent, Folder.deleted_at.is_(None))
            .order_by(func.lower(Folder.name), Folder.id)
        )
        return list(result)

    async def folder_name_taken(
        self,
        workspace_id: uuid.UUID,
        parent_id: uuid.UUID | None,
        name: str,
        *,
        exclude: uuid.UUID | None = None,
    ) -> bool:
        parent = Folder.parent_id.is_(None) if parent_id is None else Folder.parent_id == parent_id
        conds = [
            Folder.workspace_id == workspace_id,
            parent,
            Folder.name == name,
            Folder.deleted_at.is_(None),
        ]
        if exclude:
            conds.append(Folder.id != exclude)
        return bool(await self.session.scalar(select(exists().where(and_(*conds)))))

    async def folder_ancestors(self, folder_id: uuid.UUID) -> list[uuid.UUID]:
        """Ids from `folder_id` up to the root (recursive CTE), for cycle checks."""
        base = select(Folder.id, Folder.parent_id).where(Folder.id == folder_id)
        cte = base.cte(recursive=True)
        cte = cte.union_all(
            select(Folder.id, Folder.parent_id).join(cte, Folder.id == cte.c.parent_id)
        )
        return list(await self.session.scalars(select(cte.c.id)))

    async def folder_has_children(self, folder_id: uuid.UUID) -> bool:
        sub = exists().where(Folder.parent_id == folder_id, Folder.deleted_at.is_(None))
        docs = exists().where(Document.folder_id == folder_id, Document.deleted_at.is_(None))
        return bool(await self.session.scalar(select(or_(sub, docs))))

    # ------------------------------------------------------------ audit

    async def log(
        self,
        *,
        action: str,
        actor_id: uuid.UUID | None,
        workspace_id: uuid.UUID | None,
        document_id: uuid.UUID | None = None,
        ip: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.session.add(
            ActivityLog(
                id=uuid7(),
                action=action,
                actor_id=actor_id,
                workspace_id=workspace_id,
                document_id=document_id,
                ip=ip,
                metadata_=metadata or {},
            )
        )
