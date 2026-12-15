"""Page operations, version restore and export (spec §7 "Page operations", Phase 6).

Every call validates what it cheaply can (permissions, page numbers, document state), records a
`ProcessingJob` and returns it: the PDF work happens in the `pdf_ops` worker, never here.

- Page numbers in requests are 1-based, like the UI. Job params store 0-based indexes.
- `Idempotency-Key`: the same key with the same request returns the first job (one job, however
  often it is retried). The same key with a different request is a 409.
- Version-producing ops pin the version they were asked against (`base_version_id`). Only one
  runs per document at a time (409 `operation_in_progress`).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.core import job_secrets
from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.db.uuid7 import uuid7
from app.models import Document, DocumentVersion, ProcessingJob, User
from app.models.enums import VERSION_JOB_TYPES, DocumentStatus, JobStatus, JobType
from app.pdf.ranges import parse_ranges, split_groups
from app.permissions import Action, authorize
from app.permissions.resolver import load_document_grants, load_workspace_grants
from app.repositories.documents import DocumentRepository
from app.repositories.sql import SqlUnitOfWork
from app.services.documents import download_name
from app.services.gateways import JobDispatcher, UploadStorage

MAX_OUTPUTS = 100  # documents one split may create
MAX_MERGE = 20


@dataclass(frozen=True, slots=True)
class OrganizePage:
    page: int  # 1-based source page
    rotate: int = 0


@dataclass(frozen=True, slots=True)
class MergePart:
    document_id: uuid.UUID
    pages: str | None = None  # "1-3,5"; None = all


@dataclass(frozen=True, slots=True)
class ExportDownload:
    url: str
    file_name: str
    expires_in: int


def _invalid(field: str, msg: str, *, code: str = "invalid_pages") -> UnprocessableError:
    return UnprocessableError(
        msg, code=code, errors=[{"loc": ["body", field], "msg": msg, "type": "value_error"}]
    )


def _stem(name: str) -> str:
    return PurePosixPath(name).stem if name.lower().endswith(".pdf") else name


def _fingerprint(job_type: JobType, target: uuid.UUID | None, request: dict[str, Any]) -> str:
    body = json.dumps([job_type.value, str(target), request], sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


class PageOpsService:
    def __init__(
        self,
        *,
        settings: Settings,
        repo: DocumentRepository,
        uow: SqlUnitOfWork,
        dispatcher: JobDispatcher,
        storage: UploadStorage,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.uow = uow
        self.dispatcher = dispatcher
        self.storage = storage

    # ------------------------------------------------------------ helpers

    async def _document(
        self, actor: User, document_id: uuid.UUID, *actions: Action, lock: bool = False
    ) -> Document:
        grants = await load_document_grants(
            self.repo.session, user_id=actor.id, document_id=document_id
        )
        for action in actions:
            authorize(grants, action, resource="document")
        doc = await self.repo.get(document_id, for_update=lock)
        if doc is None:
            raise NotFoundError("Document not found", code="document_not_found")
        if doc.status is not DocumentStatus.READY or doc.current_version_id is None:
            raise ConflictError("The document is not ready yet", code="document_not_ready")
        return doc

    async def _can_create_in(self, actor: User, workspace_id: uuid.UUID) -> None:
        grants = await load_workspace_grants(
            self.repo.session, user_id=actor.id, workspace_id=workspace_id
        )
        authorize(grants, Action.WORKSPACE_CREATE_CONTENT, resource="workspace")

    async def _replay(self, actor: User, key: str | None, fingerprint: str) -> ProcessingJob | None:
        if not key:
            return None
        existing = await self.repo.find_job_by_idempotency_key(actor.id, key)
        if existing is None:
            return None
        if existing.params.get("request_hash") != fingerprint:
            raise ConflictError(
                "Idempotency-Key was already used for another request",
                code="idempotency_key_reused",
            )
        return existing

    async def _enqueue(
        self,
        actor: User,
        *,
        job_type: JobType,
        document_id: uuid.UUID,
        params: dict[str, Any],
        key: str | None,
        fingerprint: str,
        ip: str | None,
        workspace_id: uuid.UUID,
        before_dispatch: Callable[[ProcessingJob], Awaitable[None]] | None = None,
    ) -> ProcessingJob:
        job = ProcessingJob(
            id=uuid7(),
            document_id=document_id,
            user_id=actor.id,
            job_type=job_type,
            status=JobStatus.QUEUED,
            progress=0,
            params={**params, "request_hash": fingerprint},
            attempts=0,
            idempotency_key=key,
        )
        await self.repo.add(job)
        await self.repo.log(
            action=f"job.{job_type.value}",
            actor_id=actor.id,
            workspace_id=workspace_id,
            document_id=document_id,
            ip=ip,
            metadata={"job_id": str(job.id)},
        )
        try:
            await self.uow.commit()
        except IntegrityError:
            # A concurrent request with the same key won the race: answer with its job.
            await self.uow.rollback()
            existing = await self._replay(actor, key, fingerprint) if key else None
            if existing is None:
                raise
            return existing
        if before_dispatch is not None:
            await before_dispatch(job)
        enqueue = (
            self.dispatcher.enqueue_ocr
            if job_type is JobType.OCR
            else self.dispatcher.enqueue_pdf_op
        )
        job.celery_task_id = enqueue(job.id)
        await self.uow.commit()
        return job

    @staticmethod
    def _pages(numbers: Sequence[int], page_count: int, field: str = "pages") -> list[int]:
        if not numbers:
            raise _invalid(field, "Choose at least one page")
        bad = [n for n in numbers if not 1 <= n <= page_count]
        if bad:
            raise _invalid(field, f"Pages must be between 1 and {page_count}")
        return [n - 1 for n in numbers]

    @staticmethod
    def _ranges(text: str, page_count: int, field: str) -> list[int]:
        try:
            return parse_ranges(text, page_count)
        except ValueError as exc:
            raise _invalid(field, str(exc)) from exc

    # ------------------------------------------------------------ new version

    async def _version_op(
        self,
        actor: User,
        document_id: uuid.UUID,
        job_type: JobType,
        request: dict[str, Any],
        build: Any,
        *,
        key: str | None,
        ip: str | None,
    ) -> ProcessingJob:
        fingerprint = _fingerprint(job_type, document_id, request)
        if (job := await self._replay(actor, key, fingerprint)) is not None:
            return job
        doc = await self._document(
            actor, document_id, Action.DOCUMENT_READ, Action.DOCUMENT_EDIT, lock=True
        )
        if await self.repo.active_job(doc.id, VERSION_JOB_TYPES) is not None:
            raise ConflictError(
                "Another page operation is still running on this document",
                code="operation_in_progress",
            )
        params: dict[str, Any] = await build(doc)
        params["base_version_id"] = str(doc.current_version_id)
        return await self._enqueue(
            actor,
            job_type=job_type,
            document_id=doc.id,
            params=params,
            key=key,
            fingerprint=fingerprint,
            ip=ip,
            workspace_id=doc.workspace_id,
        )

    async def organize(
        self,
        actor: User,
        document_id: uuid.UUID,
        pages: Sequence[OrganizePage],
        *,
        job_type: JobType = JobType.ORGANIZE,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        """The organize grid's Apply: the final page list, with rotations, as one job."""

        async def build(doc: Document) -> dict[str, Any]:
            count = doc.page_count or 0
            sources = self._pages([p.page for p in pages], count)
            if len(set(sources)) != len(sources):
                raise _invalid("pages", "Each page may appear only once")
            for p in pages:
                if p.rotate % 90:
                    raise _invalid("pages", "Rotation must be a multiple of 90", code="bad_angle")
            if sources == list(range(count)) and not any(p.rotate % 360 for p in pages):
                raise _invalid("pages", "Nothing to change", code="no_change")
            return {
                "pages": [
                    {"source": s, "rotate": p.rotate % 360}
                    for s, p in zip(sources, pages, strict=True)
                ]
            }

        request = {"pages": [[p.page, p.rotate] for p in pages]}
        return await self._version_op(actor, document_id, job_type, request, build, key=key, ip=ip)

    async def rotate(
        self,
        actor: User,
        document_id: uuid.UUID,
        pages: Sequence[int],
        degrees: int,
        *,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        if degrees % 90 or not degrees % 360:
            raise _invalid(
                "degrees", "degrees must be 90, 180 or 270 (or negative)", code="bad_angle"
            )
        doc = await self._document(actor, document_id, Action.DOCUMENT_READ)
        chosen = set(self._pages(pages, doc.page_count or 0))
        plan = [
            OrganizePage(i + 1, degrees if i in chosen else 0) for i in range(doc.page_count or 0)
        ]
        return await self.organize(
            actor, document_id, plan, job_type=JobType.ROTATE, key=key, ip=ip
        )

    async def reorder(
        self,
        actor: User,
        document_id: uuid.UUID,
        order: Sequence[int],
        *,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        doc = await self._document(actor, document_id, Action.DOCUMENT_READ)
        count = doc.page_count or 0
        if sorted(order) != list(range(1, count + 1)):
            raise _invalid("order", f"order must list every page 1-{count} exactly once")
        return await self.organize(
            actor,
            document_id,
            [OrganizePage(n) for n in order],
            job_type=JobType.REORDER,
            key=key,
            ip=ip,
        )

    async def delete_pages(
        self,
        actor: User,
        document_id: uuid.UUID,
        pages: Sequence[int],
        *,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        doc = await self._document(actor, document_id, Action.DOCUMENT_READ)
        count = doc.page_count or 0
        gone = set(self._pages(pages, count))
        if len(gone) >= count:
            raise _invalid("pages", "A document needs at least one page", code="no_pages_left")
        keep = [OrganizePage(i + 1) for i in range(count) if i not in gone]
        return await self.organize(
            actor, document_id, keep, job_type=JobType.DELETE_PAGES, key=key, ip=ip
        )

    async def insert(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        source_document_id: uuid.UUID,
        after_page: int,
        source_pages: str | None,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        async def build(doc: Document) -> dict[str, Any]:
            if not 0 <= after_page <= (doc.page_count or 0):
                raise _invalid("after_page", f"after_page must be 0-{doc.page_count}")
            source = await self._document(
                actor, source_document_id, Action.DOCUMENT_READ, Action.DOCUMENT_DOWNLOAD
            )
            pages = (
                self._ranges(source_pages, source.page_count or 0, "source_pages")
                if source_pages
                else None
            )
            return {
                "source_document_id": str(source.id),
                "source_version_id": str(source.current_version_id),
                "after": after_page - 1,
                "pages": pages,
            }

        request = {"source": str(source_document_id), "after": after_page, "pages": source_pages}
        return await self._version_op(
            actor, document_id, JobType.INSERT_PAGES, request, build, key=key, ip=ip
        )

    async def compress(
        self, actor: User, document_id: uuid.UUID, *, key: str | None = None, ip: str | None = None
    ) -> ProcessingJob:
        async def build(_: Document) -> dict[str, Any]:
            return {}

        return await self._version_op(
            actor, document_id, JobType.COMPRESS, {}, build, key=key, ip=ip
        )

    async def ocr(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        language: str = "eng",
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        """Add a text layer to scanned pages (new version, `ocr` queue)."""

        async def build(_: Document) -> dict[str, Any]:
            return {"language": language}

        return await self._version_op(
            actor, document_id, JobType.OCR, {"language": language}, build, key=key, ip=ip
        )

    async def restore_version(
        self,
        actor: User,
        document_id: uuid.UUID,
        version_number: int,
        *,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        async def build(doc: Document) -> dict[str, Any]:
            version = await self.repo.get_version_by_number(doc.id, version_number)
            if version is None:
                raise NotFoundError("Version not found", code="version_not_found")
            if version.id == doc.current_version_id:
                raise ConflictError("That is already the current version", code="already_current")
            return {"version_id": str(version.id), "restored_number": version.version_number}

        return await self._version_op(
            actor,
            document_id,
            JobType.RESTORE_VERSION,
            {"version": version_number},
            build,
            key=key,
            ip=ip,
        )

    async def redact(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        purge_history: bool = True,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        """Apply the current version's redaction marks permanently (new version)."""
        grants = await load_document_grants(
            self.repo.session, user_id=actor.id, document_id=document_id
        )
        authorize(grants, Action.DOCUMENT_READ, resource="document")
        authorize(grants, Action.DOCUMENT_REDACT, resource="document")
        if purge_history:
            # Deleting history is as strong as deleting the document.
            authorize(grants, Action.DOCUMENT_DELETE, resource="document")

        async def build(_: Document) -> dict[str, Any]:
            return {"purge_history": purge_history}

        return await self._version_op(
            actor,
            document_id,
            JobType.REDACT,
            {"purge_history": purge_history},
            build,
            key=key,
            ip=ip,
        )

    # ------------------------------------------------------------ new documents

    async def _new_docs(
        self,
        actor: User,
        *,
        job_type: JobType,
        anchor: Document,
        params: dict[str, Any],
        names: list[str],
        folder_id: uuid.UUID | None,
        key: str | None,
        fingerprint: str,
        ip: str | None,
    ) -> ProcessingJob:
        await self._can_create_in(actor, anchor.workspace_id)
        if folder_id is not None:
            folder = await self.repo.get_folder(folder_id)
            if (
                folder is None
                or folder.deleted_at is not None
                or folder.workspace_id != anchor.workspace_id
            ):
                raise NotFoundError("Folder not found", code="folder_not_found")
        params |= {
            "workspace_id": str(anchor.workspace_id),
            "folder_id": str(folder_id) if folder_id else None,
            "outputs": [{"document_id": str(uuid7()), "name": n[:255]} for n in names],
        }
        return await self._enqueue(
            actor,
            job_type=job_type,
            document_id=anchor.id,
            params=params,
            key=key,
            fingerprint=fingerprint,
            ip=ip,
            workspace_id=anchor.workspace_id,
        )

    async def extract(
        self,
        actor: User,
        document_id: uuid.UUID,
        pages: Sequence[int],
        *,
        name: str | None,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        request = {"pages": list(pages), "name": name}
        fingerprint = _fingerprint(JobType.EXTRACT_PAGES, document_id, request)
        if (job := await self._replay(actor, key, fingerprint)) is not None:
            return job
        doc = await self._document(
            actor, document_id, Action.DOCUMENT_READ, Action.DOCUMENT_DOWNLOAD
        )
        indexes = self._pages(pages, doc.page_count or 0)
        return await self._new_docs(
            actor,
            job_type=JobType.EXTRACT_PAGES,
            anchor=doc,
            params={"version_id": str(doc.current_version_id), "pages": indexes},
            names=[name or f"{_stem(doc.name)} (extract).pdf"],
            folder_id=doc.folder_id,
            key=key,
            fingerprint=fingerprint,
            ip=ip,
        )

    async def split(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        ranges: Sequence[str] | None,
        every_n: int | None,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        request = {"ranges": list(ranges) if ranges else None, "every_n": every_n}
        fingerprint = _fingerprint(JobType.SPLIT, document_id, request)
        if (job := await self._replay(actor, key, fingerprint)) is not None:
            return job
        doc = await self._document(
            actor, document_id, Action.DOCUMENT_READ, Action.DOCUMENT_DOWNLOAD
        )
        try:
            groups = split_groups(doc.page_count or 0, ranges=ranges, every_n=every_n)
        except ValueError as exc:
            raise _invalid("ranges", str(exc)) from exc
        if not groups or len(groups) > MAX_OUTPUTS:
            raise _invalid("ranges", f"A split makes between 1 and {MAX_OUTPUTS} documents")
        stem = _stem(doc.name)
        return await self._new_docs(
            actor,
            job_type=JobType.SPLIT,
            anchor=doc,
            params={"version_id": str(doc.current_version_id), "groups": groups},
            names=[f"{stem} (part {i + 1}).pdf" for i in range(len(groups))],
            folder_id=doc.folder_id,
            key=key,
            fingerprint=fingerprint,
            ip=ip,
        )

    async def merge(
        self,
        actor: User,
        parts: Sequence[MergePart],
        *,
        name: str,
        folder_id: uuid.UUID | None,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        if not 1 <= len(parts) <= MAX_MERGE:
            raise _invalid("document_ids", f"Merge between 1 and {MAX_MERGE} documents")
        request = {
            "parts": [[str(p.document_id), p.pages] for p in parts],
            "name": name,
            "folder_id": str(folder_id) if folder_id else None,
        }
        fingerprint = _fingerprint(JobType.MERGE, None, request)
        if (job := await self._replay(actor, key, fingerprint)) is not None:
            return job
        resolved: list[dict[str, Any]] = []
        docs: list[Document] = []
        for i, part in enumerate(parts):
            doc = await self._document(
                actor, part.document_id, Action.DOCUMENT_READ, Action.DOCUMENT_DOWNLOAD
            )
            docs.append(doc)
            pages = (
                self._ranges(part.pages, doc.page_count or 0, f"page_ranges.{i}")
                if part.pages
                else None
            )
            resolved.append({"version_id": str(doc.current_version_id), "pages": pages})
        return await self._new_docs(
            actor,
            job_type=JobType.MERGE,
            anchor=docs[0],
            params={"parts": resolved},
            names=[name if name.lower().endswith(".pdf") else f"{name}.pdf"],
            folder_id=folder_id,
            key=key,
            fingerprint=fingerprint,
            ip=ip,
        )

    # ------------------------------------------------------------ export

    async def export(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        flatten: bool,
        version_number: int | None,
        password: str | None = None,
        key: str | None = None,
        ip: str | None = None,
    ) -> ProcessingJob:
        # The password itself never enters the request hash or the database (D-058).
        request = {"flatten": flatten, "version": version_number, "protected": bool(password)}
        fingerprint = _fingerprint(JobType.FLATTEN_EXPORT, document_id, request)
        if (job := await self._replay(actor, key, fingerprint)) is not None:
            return job
        doc = await self._document(
            actor, document_id, Action.DOCUMENT_READ, Action.DOCUMENT_DOWNLOAD
        )
        version: DocumentVersion | None = (
            await self.repo.get_version_by_number(doc.id, version_number)
            if version_number is not None
            else await self.repo.get_version(doc.current_version_id)  # type: ignore[arg-type]
        )
        if version is None:
            raise NotFoundError("Version not found", code="version_not_found")
        suffix = "flattened" if flatten else "annotated"

        async def stash(job: ProcessingJob) -> None:
            if password:
                await job_secrets.put(
                    job.id,
                    "password",
                    password,
                    ttl_seconds=self.settings.export_password_ttl_seconds,
                )

        return await self._enqueue(
            actor,
            job_type=JobType.FLATTEN_EXPORT,
            document_id=doc.id,
            params={
                "version_id": str(version.id),
                "flatten": flatten,
                "protected": bool(password),
                "file_name": f"{_stem(download_name(doc.name))} ({suffix}).pdf",
            },
            key=key,
            fingerprint=fingerprint,
            ip=ip,
            workspace_id=doc.workspace_id,
            before_dispatch=stash,
        )

    async def export_download(
        self, actor: User, job_id: uuid.UUID, *, ip: str | None
    ) -> ExportDownload:
        """The finished export of a job the actor started (exports are personal)."""
        job = await self.repo.get_job(job_id)
        if job is None or job.user_id != actor.id or job.job_type is not JobType.FLATTEN_EXPORT:
            raise NotFoundError("Job not found", code="job_not_found")
        if job.status is not JobStatus.SUCCEEDED or not job.result:
            raise ConflictError("The export is not ready", code="export_not_ready")
        if job.document_id is not None:
            # Access can be revoked after the export ran.
            await self._document(
                actor, job.document_id, Action.DOCUMENT_READ, Action.DOCUMENT_DOWNLOAD
            )
        ttl = self.settings.s3_presign_ttl_seconds
        name = str(job.result.get("file_name") or "export.pdf")
        url = self.storage.presign_get(str(job.result["export_key"]), download_name=name, ttl=ttl)
        doc = await self.repo.get(job.document_id) if job.document_id else None
        await self.repo.log(
            action="document.downloaded",
            actor_id=actor.id,
            workspace_id=doc.workspace_id if doc else None,
            document_id=job.document_id,
            ip=ip,
            metadata={"export_job": str(job.id), "flatten": bool(job.result.get("flatten"))},
        )
        await self.uow.commit()
        return ExportDownload(url=url, file_name=name, expires_in=ttl)
