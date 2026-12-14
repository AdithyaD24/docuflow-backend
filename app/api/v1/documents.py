"""Documents: upload, list, detail, rename/move, trash/restore, download, versions, thumbnails."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Query, Response, status
from fastapi.responses import RedirectResponse

from app.api.deps import (
    ClientInfoDep,
    CurrentUser,
    DocumentServiceDep,
    LimitDep,
    PageOpsServiceDep,
)
from app.core.errors import BadRequestError
from app.models.enums import DocumentStatus
from app.repositories.documents import DocumentFilter, SortKey
from app.schemas.common import JobAccepted, Page, Problem
from app.schemas.document import (
    DocumentDetailOut,
    DocumentOut,
    DocumentUpdate,
    DownloadOut,
    PageOut,
    UploadComplete,
    UploadCreate,
    UploadPart,
    UploadPlanOut,
    VersionOut,
    ViewSourceOut,
    permission_name,
)
from app.services.documents import etag

router = APIRouter(prefix="/documents", tags=["documents"])
PROBLEMS: dict[int | str, dict[str, object]] = {
    s: {"model": Problem} for s in (400, 401, 403, 404, 409, 412, 413, 415, 422, 428)
}


@router.post(
    "/uploads",
    status_code=status.HTTP_201_CREATED,
    response_model=UploadPlanOut,
    responses=PROBLEMS,
    summary="Start an upload: returns presigned PUT or multipart part URLs",
)
async def create_upload(
    body: UploadCreate, user: CurrentUser, svc: DocumentServiceDep
) -> UploadPlanOut:
    plan = await svc.create_upload(
        user,
        workspace_id=body.workspace_id,
        folder_id=body.folder_id,
        name=body.name,
        size_bytes=body.size_bytes,
        content_type=body.content_type,
    )
    return UploadPlanOut(
        document_id=plan.document.id,
        method="PUT" if plan.method == "PUT" else "MULTIPART",
        expires_in=plan.expires_in,
        url=plan.url,
        headers={"Content-Type": "application/pdf"} if plan.method == "PUT" else {},
        upload_id=plan.upload_id,
        part_size=plan.part_size,
        parts=[UploadPart(part_number=p.part_number, url=p.url) for p in plan.parts],
    )


@router.post(
    "/uploads/{document_id}/complete",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobAccepted,
    responses=PROBLEMS,
    summary="Confirm the bytes are in storage and start the ingest job",
)
async def complete_upload(
    document_id: uuid.UUID,
    user: CurrentUser,
    svc: DocumentServiceDep,
    body: UploadComplete | None = None,
    idempotency_key: Annotated[str | None, Header(max_length=255)] = None,
) -> JobAccepted:
    body = body or UploadComplete()
    job = await svc.complete_upload(
        user,
        document_id,
        upload_id=body.upload_id,
        parts=[(p.part_number, p.etag) for p in body.parts] if body.parts else None,
        idempotency_key=idempotency_key,
    )
    return JobAccepted(job_id=str(job.id))


@router.get("", response_model=Page[DocumentOut], responses=PROBLEMS, summary="List documents")
async def list_documents(
    user: CurrentUser,
    svc: DocumentServiceDep,
    limit: LimitDep,
    workspace_id: uuid.UUID | None = None,
    folder_id: Annotated[
        str | None, Query(description="A folder id, or `root` for the workspace root")
    ] = None,
    status_: Annotated[DocumentStatus | None, Query(alias="status")] = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    trashed: bool = False,
    sort: SortKey = "-updated_at",
    cursor: str | None = None,
) -> Page[DocumentOut]:
    root_only = folder_id == "root"
    folder_uuid: uuid.UUID | None = None
    if folder_id and not root_only:
        try:
            folder_uuid = uuid.UUID(folder_id)
        except ValueError as exc:
            raise BadRequestError("folder_id must be a UUID or 'root'", code="bad_folder") from exc
    docs, next_cursor = await svc.list_documents(
        user,
        DocumentFilter(
            workspace_id=workspace_id,
            folder_id=folder_uuid,
            root_only=root_only,
            status=status_,
            q=q.strip() if q else None,
            trashed=trashed,
        ),
        sort=sort,
        limit=limit,
        cursor=cursor,
    )
    return Page(items=[DocumentOut.from_doc(d) for d in docs], next_cursor=next_cursor)


@router.get(
    "/{document_id}",
    response_model=DocumentDetailOut,
    responses=PROBLEMS,
    summary="Metadata, current version, pages and my permission",
)
async def get_document(
    document_id: uuid.UUID, user: CurrentUser, svc: DocumentServiceDep, response: Response
) -> DocumentDetailOut:
    detail = await svc.get(user, document_id)
    response.headers["ETag"] = etag(detail.document)
    base = DocumentOut.from_doc(detail.document).model_dump()
    return DocumentDetailOut(
        **base,
        my_permission=permission_name(detail.level),
        current_version=VersionOut.from_version(detail.version) if detail.version else None,
        pages=[
            PageOut.from_page(p, svc.thumbnail_for(p) if p.thumbnail_key else None)
            for p in detail.pages
        ],
    )


@router.patch(
    "/{document_id}",
    response_model=DocumentOut,
    responses=PROBLEMS,
    summary="Rename and/or move (requires If-Match with the ETag)",
)
async def update_document(
    document_id: uuid.UUID,
    body: DocumentUpdate,
    user: CurrentUser,
    svc: DocumentServiceDep,
    client: ClientInfoDep,
    response: Response,
    if_match: Annotated[str | None, Header()] = None,
) -> DocumentOut:
    doc = await svc.update(
        user,
        document_id,
        if_match=if_match,
        name=body.name,
        folder_id=body.folder_id,
        move="folder_id" in body.model_fields_set,
        ip=client.ip,
    )
    response.headers["ETag"] = etag(doc)
    return DocumentOut.from_doc(doc)


@router.delete(
    "/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=PROBLEMS,
    summary="Move to trash (purged after 30 days)",
)
async def trash_document(
    document_id: uuid.UUID, user: CurrentUser, svc: DocumentServiceDep, client: ClientInfoDep
) -> None:
    await svc.trash(user, document_id, ip=client.ip)


@router.post("/{document_id}/restore", response_model=DocumentOut, responses=PROBLEMS)
async def restore_document(
    document_id: uuid.UUID, user: CurrentUser, svc: DocumentServiceDep, client: ClientInfoDep
) -> DocumentOut:
    return DocumentOut.from_doc(await svc.restore(user, document_id, ip=client.ip))


@router.get(
    "/{document_id}/download",
    response_model=DownloadOut | JobAccepted,
    responses=PROBLEMS | {202: {"model": JobAccepted}},
    summary="Short-lived presigned download URL; `flatten=true` starts an export job (202)",
)
async def download_document(
    document_id: uuid.UUID,
    user: CurrentUser,
    svc: DocumentServiceDep,
    ops: PageOpsServiceDep,
    client: ClientInfoDep,
    response: Response,
    version: Annotated[int | None, Query(ge=1)] = None,
    flatten: bool = False,
    idempotency_key: Annotated[str | None, Header(max_length=255)] = None,
) -> DownloadOut | JobAccepted:
    if flatten:
        job = await ops.export(
            user,
            document_id,
            flatten=True,
            version_number=version,
            key=idempotency_key,
            ip=client.ip,
        )
        response.status_code = status.HTTP_202_ACCEPTED
        return JobAccepted(job_id=str(job.id))
    d = await svc.download(user, document_id, version_number=version, ip=client.ip)
    return DownloadOut(
        url=d.url, file_name=d.file_name, expires_in=d.expires_in, version_number=d.version_number
    )


@router.get(
    "/{document_id}/view",
    response_model=ViewSourceOut,
    responses=PROBLEMS,
    summary="Short-lived inline URL of the current version, for the viewer",
)
async def view_document(
    document_id: uuid.UUID, user: CurrentUser, svc: DocumentServiceDep, response: Response
) -> ViewSourceOut:
    v = await svc.view_source(user, document_id)
    response.headers["Cache-Control"] = "no-store"
    return ViewSourceOut(
        url=v.url, expires_in=v.expires_in, version_number=v.version_number, size_bytes=v.size_bytes
    )


@router.get("/{document_id}/versions", response_model=list[VersionOut], responses=PROBLEMS)
async def list_versions(
    document_id: uuid.UUID, user: CurrentUser, svc: DocumentServiceDep
) -> list[VersionOut]:
    return [VersionOut.from_version(v) for v in await svc.list_versions(user, document_id)]


@router.get(
    "/{document_id}/pages/{page_number}/thumbnail",
    status_code=status.HTTP_307_TEMPORARY_REDIRECT,
    responses=PROBLEMS,
    summary="Redirect to the page thumbnail (page_number is 1-based)",
)
async def page_thumbnail(
    document_id: uuid.UUID, page_number: int, user: CurrentUser, svc: DocumentServiceDep
) -> RedirectResponse:
    url = await svc.thumbnail_url(user, document_id, page_number)
    return RedirectResponse(url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)
