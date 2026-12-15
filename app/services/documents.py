"""Uploads and document management (spec §7, Phase 2).

Upload flow: `create_upload` makes a pending document and returns presigned PUT (or multipart
part) URLs; the browser sends bytes straight to S3; `complete_upload` verifies the object and
enqueues the ingest job (202). File bytes never pass through the API.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from app.core.config import Settings
from app.core.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    PreconditionFailedError,
    PreconditionRequiredError,
    UnsupportedMediaTypeError,
)
from app.db.uuid7 import uuid7
from app.models import Document, DocumentPage, DocumentVersion, ProcessingJob, User
from app.models.enums import DocumentStatus, JobStatus, JobType
from app.permissions import Action, DocumentGrants, Level, WorkspaceGrants, authorize
from app.permissions.resolver import load_document_grants, load_workspace_grants
from app.repositories.documents import DocumentFilter, DocumentRepository, SortKey
from app.repositories.sql import SqlUnitOfWork
from app.schemas.pagination import decode_keyset, encode_keyset
from app.services.gateways import JobDispatcher, UploadStorage
from app.storage import keys

PDF_MIME = "application/pdf"
MAX_PARTS = 10_000  # S3 limit
MIN_PART_SIZE = 5 * 1024 * 1024  # S3 limit (except the last part)


@dataclass(frozen=True, slots=True)
class PartUrl:
    part_number: int
    url: str


@dataclass(frozen=True, slots=True)
class UploadPlan:
    document: Document
    method: str  # "PUT" | "MULTIPART"
    expires_in: int
    url: str | None = None
    upload_id: str | None = None
    part_size: int | None = None
    parts: tuple[PartUrl, ...] = ()


@dataclass(frozen=True, slots=True)
class DocumentDetail:
    document: Document
    level: Level
    version: DocumentVersion | None
    pages: list[DocumentPage]


@dataclass(frozen=True, slots=True)
class Download:
    url: str
    file_name: str
    expires_in: int
    version_number: int


@dataclass(frozen=True, slots=True)
class ViewSource:
    url: str
    expires_in: int
    version_number: int
    size_bytes: int | None


def plan_parts(size: int, preferred_part_size: int) -> tuple[int, int]:
    """(part_size, part_count) within S3's limits."""
    part_size = max(preferred_part_size, MIN_PART_SIZE, math.ceil(size / MAX_PARTS))
    return part_size, math.ceil(size / part_size)


def parse_if_match(value: str | None) -> int:
    if value is None:
        raise PreconditionRequiredError(
            "Send If-Match with the ETag you received", code="if_match_required"
        )
    raw = value.strip().removeprefix("W/").strip('"')
    if not raw.isdigit():
        raise PreconditionFailedError("Malformed If-Match", code="etag_mismatch")
    return int(raw)


def etag(document: Document) -> str:
    return f'"{document.lock_version}"'


def download_name(name: str) -> str:
    return name if name.lower().endswith(".pdf") else f"{name}.pdf"


class DocumentService:
    def __init__(
        self,
        *,
        settings: Settings,
        repo: DocumentRepository,
        uow: SqlUnitOfWork,
        storage: UploadStorage,
        dispatcher: JobDispatcher,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.uow = uow
        self.storage = storage
        self.dispatcher = dispatcher

    @staticmethod
    def _now() -> datetime:
        return datetime.now(UTC)

    async def _grants(
        self, actor: User, document_id: uuid.UUID, *, include_deleted: bool = False
    ) -> DocumentGrants:
        return await load_document_grants(
            self.repo.session,
            user_id=actor.id,
            document_id=document_id,
            include_deleted=include_deleted,
        )

    async def _authorized(
        self,
        actor: User,
        document_id: uuid.UUID,
        action: Action,
        *,
        include_deleted: bool = False,
        for_update: bool = False,
    ) -> tuple[Document, DocumentGrants]:
        grants = await self._grants(actor, document_id, include_deleted=include_deleted)
        authorize(grants, action, resource="document")
        doc = await self.repo.get(document_id, for_update=for_update)
        if doc is None:
            raise NotFoundError("Document not found", code="document_not_found")
        return doc, grants

    # ------------------------------------------------------------ upload

    async def create_upload(
        self,
        actor: User,
        *,
        workspace_id: uuid.UUID,
        folder_id: uuid.UUID | None,
        name: str,
        size_bytes: int,
        content_type: str,
    ) -> UploadPlan:
        grants: WorkspaceGrants = await load_workspace_grants(
            self.repo.session, user_id=actor.id, workspace_id=workspace_id
        )
        authorize(grants, Action.WORKSPACE_CREATE_CONTENT, resource="workspace")
        if content_type != PDF_MIME:
            raise UnsupportedMediaTypeError("Only PDF files can be uploaded", code="not_a_pdf")
        if size_bytes > self.settings.upload_max_bytes:
            raise PayloadTooLargeError(
                f"Files are limited to {self.settings.upload_max_bytes // (1024 * 1024)} MB",
                code="file_too_large",
            )
        if folder_id is not None:
            await self._require_live_folder(folder_id, workspace_id)

        doc = Document(
            id=uuid7(),
            workspace_id=workspace_id,
            folder_id=folder_id,
            owner_id=actor.id,
            name=name,
            status=DocumentStatus.UPLOADING,
            size_bytes=size_bytes,
            mime_type=PDF_MIME,
            is_scanned=False,
            page_count=None,
            current_version_id=None,
            deleted_at=None,
        )
        await self.repo.add(doc)
        await self.uow.commit()

        key = keys.upload_key(workspace_id, doc.id)
        ttl = self.settings.upload_ttl_seconds
        if size_bytes <= self.settings.multipart_threshold_bytes:
            url = await self.storage.presign_put(key, ttl=ttl)
            return UploadPlan(document=doc, method="PUT", url=url, expires_in=ttl)

        upload_id = await self.storage.create_multipart(key)
        part_size, count = plan_parts(size_bytes, self.settings.multipart_part_size_bytes)
        parts = tuple(
            [
                PartUrl(n, await self.storage.presign_part(key, upload_id, n, ttl=ttl))
                for n in range(1, count + 1)
            ]
        )
        return UploadPlan(
            document=doc,
            method="MULTIPART",
            upload_id=upload_id,
            part_size=part_size,
            parts=parts,
            expires_in=ttl,
        )

    async def complete_upload(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        upload_id: str | None,
        parts: list[tuple[int, str]] | None,
        idempotency_key: str | None,
    ) -> ProcessingJob:
        if idempotency_key:
            existing = await self.repo.find_job_by_idempotency_key(actor.id, idempotency_key)
            if existing is not None:
                if existing.document_id != document_id:
                    raise ConflictError(
                        "Idempotency-Key was already used for another request",
                        code="idempotency_key_reused",
                    )
                return existing

        doc, _ = await self._authorized(actor, document_id, Action.DOCUMENT_EDIT, for_update=True)
        if doc.owner_id != actor.id:
            raise NotFoundError("Upload not found", code="upload_not_found")
        if doc.status is not DocumentStatus.UPLOADING:
            job = await self.repo.latest_ingest_job(doc.id)
            if job is not None:
                return job  # already completed: same answer as the first call
            raise ConflictError("This upload can no longer be completed", code="upload_closed")

        key = keys.upload_key(doc.workspace_id, doc.id)
        if upload_id:
            if not parts:
                raise BadRequestError("parts are required for multipart uploads", code="no_parts")
            try:
                await self.storage.complete_multipart(key, upload_id, parts)
            except Exception as exc:
                raise BadRequestError(
                    "The multipart upload could not be completed; check part ETags",
                    code="multipart_incomplete",
                ) from exc

        size = await self.storage.object_size(key)
        if size is None:
            raise ConflictError("The file hasn't been uploaded yet", code="upload_incomplete")
        if size > self.settings.upload_max_bytes or (doc.size_bytes and size != doc.size_bytes):
            await self.storage.delete(key)
            doc.status = DocumentStatus.FAILED
            await self.uow.commit()
            raise BadRequestError(
                "The uploaded file doesn't match the declared size", code="size_mismatch"
            )

        job = ProcessingJob(
            id=uuid7(),
            document_id=doc.id,
            user_id=actor.id,
            job_type=JobType.INGEST,
            status=JobStatus.QUEUED,
            progress=0,
            params={"upload_key": key},
            attempts=0,
            idempotency_key=idempotency_key,
        )
        await self.repo.add(job)
        doc.status = DocumentStatus.SCANNING
        await self.uow.commit()

        job.celery_task_id = self.dispatcher.enqueue_ingest(job.id)
        await self.uow.commit()
        return job

    # ------------------------------------------------------------ read

    async def list_documents(
        self,
        actor: User,
        flt: DocumentFilter,
        *,
        sort: SortKey,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[Document], str | None]:
        # Permission filtering happens in SQL: workspace membership OR an explicit share.
        rows = await self.repo.list_accessible(
            actor.id,
            flt,
            now=self._now(),
            sort=sort,
            limit=limit + 1,
            after=decode_keyset(cursor, size=2),
        )
        page = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            last = page[-1]
            column = sort.lstrip("-")
            next_cursor = encode_keyset([getattr(last, column), last.id])
        return page, next_cursor

    async def get(self, actor: User, document_id: uuid.UUID) -> DocumentDetail:
        doc, grants = await self._authorized(actor, document_id, Action.DOCUMENT_READ)
        return await self.detail_of(doc, grants.level)

    async def detail_of(self, doc: Document, level: Level) -> DocumentDetail:
        """Detail of a document the caller already authorized (also share-link guests)."""
        version = (
            await self.repo.get_version(doc.current_version_id) if doc.current_version_id else None
        )
        pages = await self.repo.list_pages(version.id) if version else []
        return DocumentDetail(doc, level, version, pages)

    async def list_versions(self, actor: User, document_id: uuid.UUID) -> list[DocumentVersion]:
        await self._authorized(actor, document_id, Action.DOCUMENT_READ)
        return await self.repo.list_versions(document_id)

    async def thumbnail_url(self, actor: User, document_id: uuid.UUID, page_number: int) -> str:
        doc, _ = await self._authorized(actor, document_id, Action.DOCUMENT_READ)
        page = (
            await self.repo.get_page(doc.current_version_id, page_number - 1)
            if doc.current_version_id and page_number >= 1
            else None
        )
        if page is None or not page.thumbnail_key:
            raise NotFoundError("Page not found", code="page_not_found")
        return self.thumbnail_for(page)

    def thumbnail_for(self, page: DocumentPage) -> str:
        assert page.thumbnail_key  # noqa: S101
        return self.storage.presign_get(
            page.thumbnail_key, download_name=None, ttl=self.settings.s3_presign_ttl_seconds
        )

    async def download(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        version_number: int | None,
        ip: str | None,
    ) -> Download:
        """The stored file as is. With annotations, see `PageOpsService.export`."""
        doc, _ = await self._authorized(actor, document_id, Action.DOCUMENT_DOWNLOAD)
        if doc.status is not DocumentStatus.READY or doc.current_version_id is None:
            raise ConflictError("The document is not ready yet", code="document_not_ready")
        version = (
            await self.repo.get_version_by_number(doc.id, version_number)
            if version_number is not None
            else await self.repo.get_version(doc.current_version_id)
        )
        if version is None:
            raise NotFoundError("Version not found", code="version_not_found")

        ttl = self.settings.s3_presign_ttl_seconds
        name = download_name(doc.name)
        url = self.storage.presign_get(version.storage_key, download_name=name, ttl=ttl)
        await self.repo.log(
            action="document.downloaded",
            actor_id=actor.id,
            workspace_id=doc.workspace_id,
            document_id=doc.id,
            ip=ip,
            metadata={"version": version.version_number},
        )
        await self.uow.commit()
        return Download(
            url=url, file_name=name, expires_in=ttl, version_number=version.version_number
        )

    async def view_source(self, actor: User, document_id: uuid.UUID) -> ViewSource:
        """Inline URL for the in-browser viewer (PDF.js range requests). Reading is not an
        audited event (spec §11 audits downloads), and the URL has no attachment disposition.
        The viewer asks for a fresh URL when one expires (DECISIONS D-038)."""
        doc, _ = await self._authorized(actor, document_id, Action.DOCUMENT_READ)
        return await self.view_source_of(doc)

    async def view_source_of(self, doc: Document) -> ViewSource:
        """Inline URL for a document the caller already authorized."""
        if doc.status is not DocumentStatus.READY or doc.current_version_id is None:
            raise ConflictError("The document is not ready yet", code="document_not_ready")
        version = await self.repo.get_version(doc.current_version_id)
        if version is None:
            raise NotFoundError("Version not found", code="version_not_found")
        ttl = self.settings.s3_presign_ttl_seconds
        return ViewSource(
            url=self.storage.presign_get(version.storage_key, download_name=None, ttl=ttl),
            expires_in=ttl,
            version_number=version.version_number,
            size_bytes=version.size_bytes,
        )

    # ------------------------------------------------------------ write

    async def update(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        if_match: str | None,
        name: str | None,
        folder_id: uuid.UUID | None,
        move: bool,
        ip: str | None,
    ) -> Document:
        expected = parse_if_match(if_match)
        doc, _ = await self._authorized(actor, document_id, Action.DOCUMENT_EDIT, for_update=True)
        if doc.lock_version != expected:
            raise PreconditionFailedError(
                "The document changed since you loaded it", code="etag_mismatch"
            )
        changes: dict[str, dict[str, str | None]] = {}
        if name is not None and name != doc.name:
            changes["name"] = {"from": doc.name, "to": name}
            doc.name = name
        if move and folder_id != doc.folder_id:
            if folder_id is not None:
                await self._require_live_folder(folder_id, doc.workspace_id)
            changes["folder_id"] = {
                "from": str(doc.folder_id) if doc.folder_id else None,
                "to": str(folder_id) if folder_id else None,
            }
            doc.folder_id = folder_id
        if changes:
            await self.repo.log(
                action="document.updated",
                actor_id=actor.id,
                workspace_id=doc.workspace_id,
                document_id=doc.id,
                ip=ip,
                metadata=dict(changes),
            )
            await self.uow.flush()
        await self.uow.commit()
        return doc

    async def trash(self, actor: User, document_id: uuid.UUID, *, ip: str | None) -> None:
        doc, _ = await self._authorized(actor, document_id, Action.DOCUMENT_DELETE, for_update=True)
        doc.deleted_at = self._now()
        await self.repo.log(
            action="document.trashed",
            actor_id=actor.id,
            workspace_id=doc.workspace_id,
            document_id=doc.id,
            ip=ip,
        )
        await self.uow.commit()

    async def restore(self, actor: User, document_id: uuid.UUID, *, ip: str | None) -> Document:
        doc, _ = await self._authorized(
            actor, document_id, Action.DOCUMENT_DELETE, include_deleted=True, for_update=True
        )
        if doc.deleted_at is None:
            return doc
        if doc.folder_id is not None:
            folder = await self.repo.get_folder(doc.folder_id)
            if folder is None or folder.deleted_at is not None:
                doc.folder_id = None  # its folder is gone: restore to the workspace root
        doc.deleted_at = None
        await self.repo.log(
            action="document.restored",
            actor_id=actor.id,
            workspace_id=doc.workspace_id,
            document_id=doc.id,
            ip=ip,
        )
        await self.uow.commit()
        return doc

    async def _require_live_folder(self, folder_id: uuid.UUID, workspace_id: uuid.UUID) -> None:
        folder = await self.repo.get_folder(folder_id)
        if folder is None or folder.deleted_at is not None or folder.workspace_id != workspace_id:
            raise NotFoundError("Folder not found", code="folder_not_found")
