"""Annotations (with XFDF import/export) and comment threads (spec §7, Phase 4)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, Response, status

from app.api.deps import AnnotationServiceDep, ClientInfoDep, CurrentUser, WriteRateLimit
from app.core.errors import PayloadTooLargeError
from app.schemas.annotation import (
    AnnotationCreate,
    AnnotationList,
    AnnotationOut,
    AnnotationUpdate,
    CommentCreate,
    CommentOut,
    CommentUpdate,
    ImportResult,
    ImportSkipped,
    MentionableOut,
    ThreadCreate,
    ThreadOut,
    ThreadStatus,
)
from app.schemas.common import Problem
from app.services.annotations import AnnotationChanges, AnnotationDraft
from app.services.xfdf import XFDF_MEDIA_TYPE

router = APIRouter(tags=["annotations"])
comments_router = APIRouter(tags=["comments"])

PROBLEMS: dict[int | str, dict[str, object]] = {
    s: {"model": Problem} for s in (400, 401, 403, 404, 409, 412, 413, 422, 428)
}
MAX_XFDF_BYTES = 2 * 1024 * 1024
MAX_SKIPPED_LISTED = 100


def _etag(rev: int) -> str:
    return f'"{rev}"'


# ------------------------------------------------------------------ annotations


@router.get(
    "/documents/{document_id}/annotations",
    response_model=AnnotationList,
    responses=PROBLEMS,
    summary="Annotations on the current version",
    description="Pass the previous response's `synced_at` as `since` to receive only what "
    "changed after it, deletions included as tombstones (`deleted_at` set).",
)
async def list_annotations(
    document_id: uuid.UUID,
    user: CurrentUser,
    svc: AnnotationServiceDep,
    response: Response,
    page_index: Annotated[int | None, Query(ge=0, description="0-based page")] = None,
    since: datetime | None = None,
) -> AnnotationList:
    listing = await svc.list_annotations(user, document_id, page_index=page_index, since=since)
    response.headers["Cache-Control"] = "no-store"
    return AnnotationList(items=listing.items, synced_at=listing.synced_at)


@router.post(
    "/documents/{document_id}/annotations",
    dependencies=[WriteRateLimit],
    status_code=status.HTTP_201_CREATED,
    response_model=AnnotationOut,
    responses=PROBLEMS | {200: {"model": AnnotationOut, "description": "Retry of a create"}},
    summary="Create an annotation",
)
async def create_annotation(
    document_id: uuid.UUID,
    body: AnnotationCreate,
    user: CurrentUser,
    svc: AnnotationServiceDep,
    response: Response,
) -> AnnotationOut:
    out, created = await svc.create_annotation(
        user,
        document_id,
        AnnotationDraft(
            id=body.id,
            page_index=body.page_index,
            type=body.type,
            geometry=body.geometry,
            style=body.style.model_dump(exclude_none=True) if body.style else None,
            content=body.content,
        ),
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    response.headers["ETag"] = _etag(out.rev)
    return out


@router.get(
    "/documents/{document_id}/annotations/export.xfdf",
    response_class=Response,
    responses=PROBLEMS | {200: {"content": {XFDF_MEDIA_TYPE: {}}, "description": "XFDF file"}},
    summary="Export the current version's annotations as XFDF",
)
async def export_xfdf(
    document_id: uuid.UUID, user: CurrentUser, svc: AnnotationServiceDep, client: ClientInfoDep
) -> Response:
    data, file_name = await svc.export_xfdf(user, document_id, ip=client.ip)
    ascii_name = file_name.encode("ascii", "replace").decode().replace('"', "'")
    return Response(
        data,
        media_type=XFDF_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{ascii_name}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post(
    "/documents/{document_id}/annotations/import",
    dependencies=[WriteRateLimit],
    status_code=status.HTTP_201_CREATED,
    response_model=ImportResult,
    responses=PROBLEMS,
    summary="Import annotations from an XFDF file (send the file as the request body)",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                XFDF_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}},
                "application/xml": {"schema": {"type": "string", "format": "binary"}},
            },
        }
    },
)
async def import_xfdf(
    document_id: uuid.UUID,
    request: Request,
    user: CurrentUser,
    svc: AnnotationServiceDep,
    client: ClientInfoDep,
) -> ImportResult:
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_XFDF_BYTES:
            raise PayloadTooLargeError("XFDF files are limited to 2 MB", code="file_too_large")
    outcome = await svc.import_xfdf(user, document_id, bytes(data), ip=client.ip)
    return ImportResult(
        imported=outcome.imported,
        skipped=[
            ImportSkipped(element=s.element, page=s.page, reason=s.reason)
            for s in outcome.skipped[:MAX_SKIPPED_LISTED]
        ],
        skipped_count=len(outcome.skipped),
    )


@router.get(
    "/annotations/{annotation_id}",
    response_model=AnnotationOut,
    responses=PROBLEMS,
    summary="One annotation (ETag is its rev)",
)
async def get_annotation(
    annotation_id: uuid.UUID, user: CurrentUser, svc: AnnotationServiceDep, response: Response
) -> AnnotationOut:
    out = await svc.get_annotation(user, annotation_id)
    response.headers["ETag"] = _etag(out.rev)
    return out


@router.patch(
    "/annotations/{annotation_id}",
    response_model=AnnotationOut,
    responses=PROBLEMS,
    summary="Change geometry, style or content (requires If-Match with the rev ETag)",
)
async def update_annotation(
    annotation_id: uuid.UUID,
    body: AnnotationUpdate,
    user: CurrentUser,
    svc: AnnotationServiceDep,
    response: Response,
    if_match: Annotated[str | None, Header()] = None,
) -> AnnotationOut:
    sent = body.model_fields_set & {"geometry", "style", "content"}
    out = await svc.update_annotation(
        user,
        annotation_id,
        AnnotationChanges(
            fields=frozenset(sent),
            geometry=body.geometry,
            style=body.style.model_dump(exclude_none=True) if body.style else None,
            content=body.content,
        ),
        if_match=if_match,
    )
    response.headers["ETag"] = _etag(out.rev)
    return out


@router.delete(
    "/annotations/{annotation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=PROBLEMS,
    summary="Delete (If-Match optional; restorable with /restore)",
)
async def delete_annotation(
    annotation_id: uuid.UUID,
    user: CurrentUser,
    svc: AnnotationServiceDep,
    if_match: Annotated[str | None, Header()] = None,
) -> None:
    await svc.delete_annotation(user, annotation_id, if_match=if_match)


@router.post(
    "/annotations/{annotation_id}/restore",
    dependencies=[WriteRateLimit],
    response_model=AnnotationOut,
    responses=PROBLEMS,
    summary="Bring back a deleted annotation (undo)",
)
async def restore_annotation(
    annotation_id: uuid.UUID, user: CurrentUser, svc: AnnotationServiceDep, response: Response
) -> AnnotationOut:
    out = await svc.restore_annotation(user, annotation_id)
    response.headers["ETag"] = _etag(out.rev)
    return out


# ------------------------------------------------------------------ comments


@comments_router.get(
    "/documents/{document_id}/threads",
    response_model=list[ThreadOut],
    responses=PROBLEMS,
    summary="Comment threads with their comments",
)
async def list_threads(
    document_id: uuid.UUID,
    user: CurrentUser,
    svc: AnnotationServiceDep,
    status_: Annotated[ThreadStatus, Query(alias="status")] = "all",
) -> list[ThreadOut]:
    resolved = {"open": False, "resolved": True, "all": None}[status_]
    return await svc.list_threads(user, document_id, resolved=resolved)


@comments_router.post(
    "/documents/{document_id}/threads",
    dependencies=[WriteRateLimit],
    status_code=status.HTTP_201_CREATED,
    response_model=ThreadOut,
    responses=PROBLEMS,
    summary="Start a thread on an annotation, a page or the document",
)
async def create_thread(
    document_id: uuid.UUID, body: ThreadCreate, user: CurrentUser, svc: AnnotationServiceDep
) -> ThreadOut:
    return await svc.create_thread(
        user,
        document_id,
        annotation_id=body.annotation_id,
        page_index=body.page_index,
        body=body.body,
    )


@comments_router.get(
    "/documents/{document_id}/mentionable",
    response_model=list[MentionableOut],
    responses=PROBLEMS,
    summary="People who can be @mentioned on this document",
)
async def mentionable(
    document_id: uuid.UUID,
    user: CurrentUser,
    svc: AnnotationServiceDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> list[MentionableOut]:
    people = await svc.mentionable(user, document_id, q)
    return [MentionableOut(id=p.id, name=p.name, email=p.email) for p in people]


@comments_router.post(
    "/threads/{thread_id}/comments",
    dependencies=[WriteRateLimit],
    status_code=status.HTTP_201_CREATED,
    response_model=CommentOut,
    responses=PROBLEMS,
    summary="Reply (parses @mentions into notifications; reopens a resolved thread)",
)
async def add_comment(
    thread_id: uuid.UUID, body: CommentCreate, user: CurrentUser, svc: AnnotationServiceDep
) -> CommentOut:
    return await svc.add_comment(user, thread_id, body.body)


@comments_router.post("/threads/{thread_id}/resolve", response_model=ThreadOut, responses=PROBLEMS)
async def resolve_thread(
    thread_id: uuid.UUID, user: CurrentUser, svc: AnnotationServiceDep
) -> ThreadOut:
    return await svc.set_resolved(user, thread_id, resolved=True)


@comments_router.post("/threads/{thread_id}/reopen", response_model=ThreadOut, responses=PROBLEMS)
async def reopen_thread(
    thread_id: uuid.UUID, user: CurrentUser, svc: AnnotationServiceDep
) -> ThreadOut:
    return await svc.set_resolved(user, thread_id, resolved=False)


@comments_router.patch(
    "/comments/{comment_id}",
    response_model=CommentOut,
    responses=PROBLEMS,
    summary="Edit your own comment",
)
async def update_comment(
    comment_id: uuid.UUID, body: CommentUpdate, user: CurrentUser, svc: AnnotationServiceDep
) -> CommentOut:
    return await svc.update_comment(user, comment_id, body.body)


@comments_router.delete(
    "/comments/{comment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=PROBLEMS,
    summary="Delete a comment (yours, or any as an editor)",
)
async def delete_comment(
    comment_id: uuid.UUID, user: CurrentUser, svc: AnnotationServiceDep
) -> None:
    await svc.delete_comment(user, comment_id)
