"""Page operations, version restore, compress and export: every route returns 202 + a job id
and honours `Idempotency-Key` (spec §7, Phase 6). Page numbers are 1-based."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, TypeVar

from fastapi import APIRouter, Header, status

from app.api.deps import ClientInfoDep, CurrentUser, JobRateLimit, PageOpsServiceDep
from app.schemas.common import JobAccepted, Problem
from app.schemas.page_ops import (
    DeletePages,
    ExportRequest,
    ExtractPages,
    InsertPages,
    MergeDocuments,
    OcrRequest,
    OrganizePages,
    RedactRequest,
    ReorderPages,
    RotatePages,
    SplitDocument,
)
from app.services.page_ops import MergePart, OrganizePage

router = APIRouter(prefix="/documents", tags=["page operations"])
F = TypeVar("F", bound=Callable[..., Awaitable[Any]])
PROBLEMS: dict[int | str, dict[str, object]] = {
    s: {"model": Problem} for s in (401, 403, 404, 409, 422)
}


def accepted(path: str, summary: str) -> Callable[[F], F]:
    return router.post(
        path,
        status_code=status.HTTP_202_ACCEPTED,
        response_model=JobAccepted,
        responses=PROBLEMS,
        summary=summary,
        dependencies=[JobRateLimit],
    )


IdempotencyKey = Annotated[
    str | None,
    Header(max_length=255, description="Retries with the same key return the same job"),
]


@accepted("/merge", "Merge documents into a new document")
async def merge(
    body: MergeDocuments,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    ranges = body.page_ranges or []
    parts = [
        MergePart(doc_id, ranges[i] if i < len(ranges) else None)
        for i, doc_id in enumerate(body.document_ids)
    ]
    job = await svc.merge(
        user, parts, name=body.name, folder_id=body.folder_id, key=idempotency_key, ip=client.ip
    )
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/pages/organize", "Apply the organize grid as one new version")
async def organize(
    document_id: uuid.UUID,
    body: OrganizePages,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    pages = [OrganizePage(p.page, p.rotate) for p in body.pages]
    job = await svc.organize(user, document_id, pages, key=idempotency_key, ip=client.ip)
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/pages/rotate", "Rotate pages (new version)")
async def rotate(
    document_id: uuid.UUID,
    body: RotatePages,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    job = await svc.rotate(
        user, document_id, body.pages, body.degrees, key=idempotency_key, ip=client.ip
    )
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/pages/reorder", "Reorder pages (new version)")
async def reorder(
    document_id: uuid.UUID,
    body: ReorderPages,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    job = await svc.reorder(user, document_id, body.order, key=idempotency_key, ip=client.ip)
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/pages/delete", "Delete pages (new version)")
async def delete_pages(
    document_id: uuid.UUID,
    body: DeletePages,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    job = await svc.delete_pages(user, document_id, body.pages, key=idempotency_key, ip=client.ip)
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/pages/insert", "Insert pages of another document (new version)")
async def insert_pages(
    document_id: uuid.UUID,
    body: InsertPages,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    job = await svc.insert(
        user,
        document_id,
        source_document_id=body.source_document_id,
        after_page=body.after_page,
        source_pages=body.source_pages,
        key=idempotency_key,
        ip=client.ip,
    )
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/pages/extract", "Copy pages into a new document")
async def extract_pages(
    document_id: uuid.UUID,
    body: ExtractPages,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    job = await svc.extract(
        user, document_id, body.pages, name=body.name, key=idempotency_key, ip=client.ip
    )
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/split", "Split into new documents")
async def split(
    document_id: uuid.UUID,
    body: SplitDocument,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    job = await svc.split(
        user,
        document_id,
        ranges=body.ranges,
        every_n=body.every_n,
        key=idempotency_key,
        ip=client.ip,
    )
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/compress", "Compress (new version)")
async def compress(
    document_id: uuid.UUID,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    job = await svc.compress(user, document_id, key=idempotency_key, ip=client.ip)
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/ocr", "Make a scanned document searchable (OCR, new version)")
async def ocr(
    document_id: uuid.UUID,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    body: OcrRequest | None = None,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    language = body.language if body else "eng"
    job = await svc.ocr(user, document_id, language=language, key=idempotency_key, ip=client.ip)
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/versions/{version_number}/restore", "Restore an old version as a new one")
async def restore_version(
    document_id: uuid.UUID,
    version_number: int,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    job = await svc.restore_version(
        user, document_id, version_number, key=idempotency_key, ip=client.ip
    )
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/export", "Export with annotations (native PDF annotations, or flattened)")
async def export(
    document_id: uuid.UUID,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    body: ExportRequest | None = None,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    body = body or ExportRequest()
    job = await svc.export(
        user,
        document_id,
        flatten=body.flatten,
        version_number=body.version,
        password=body.password,
        key=idempotency_key,
        ip=client.ip,
    )
    return JobAccepted(job_id=str(job.id))


@accepted("/{document_id}/redact", "Apply redaction marks permanently (new version)")
async def redact(
    document_id: uuid.UUID,
    user: CurrentUser,
    svc: PageOpsServiceDep,
    client: ClientInfoDep,
    body: RedactRequest | None = None,
    idempotency_key: IdempotencyKey = None,
) -> JobAccepted:
    body = body or RedactRequest()
    job = await svc.redact(
        user, document_id, purge_history=body.purge_history, key=idempotency_key, ip=client.ip
    )
    return JobAccepted(job_id=str(job.id))
