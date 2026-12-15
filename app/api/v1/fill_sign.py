"""Fill & sign and global search (Phase 8): form fields and values, saved signatures, search.

OCR is a page operation (`POST /documents/{id}/ocr`, in page_ops). Placing a signature on a
page is an annotation of type `signature` (annotations API).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Response, status

from app.api.deps import (
    ClientInfoDep,
    CurrentUser,
    FormsServiceDep,
    SearchServiceDep,
    SignatureServiceDep,
    WriteRateLimit,
)
from app.models.enums import SignatureKind
from app.schemas.common import Problem
from app.schemas.document import DocumentOut
from app.schemas.fill_sign import (
    DocumentHit,
    FormFieldOut,
    FormFill,
    FormOut,
    PageHitOut,
    SearchOut,
    SignatureCreate,
    SignatureOut,
)
from app.services.fill_sign import Form

router = APIRouter(tags=["fill & sign"])
search_router = APIRouter(tags=["search"])
PROBLEMS: dict[int | str, dict[str, object]] = {
    s: {"model": Problem} for s in (401, 403, 404, 409, 422, 429)
}


def _form_out(form: Form) -> FormOut:
    return FormOut(
        document_id=form.document.id,
        fields=[FormFieldOut.of(f) for f in form.fields],
        values={v.name: v.value for v in form.values},
    )


@router.get(
    "/documents/{document_id}/form",
    response_model=FormOut,
    responses=PROBLEMS,
    summary="Form fields of the current version, with saved values",
)
async def get_form(document_id: uuid.UUID, user: CurrentUser, svc: FormsServiceDep) -> FormOut:
    return _form_out(await svc.form(user, document_id))


@router.put(
    "/documents/{document_id}/form",
    response_model=FormOut,
    responses=PROBLEMS,
    dependencies=[WriteRateLimit],
    summary="Save form values (merged by field name; null clears)",
)
async def fill_form(
    document_id: uuid.UUID,
    body: FormFill,
    user: CurrentUser,
    svc: FormsServiceDep,
    client: ClientInfoDep,
) -> FormOut:
    return _form_out(await svc.fill(user, document_id, dict(body.values), ip=client.ip))


@router.get(
    "/signatures",
    response_model=list[SignatureOut],
    responses=PROBLEMS,
    summary="My saved signatures",
)
async def list_signatures(user: CurrentUser, svc: SignatureServiceDep) -> list[SignatureOut]:
    return [SignatureOut.of(s) for s in await svc.list(user)]


@router.post(
    "/signatures",
    status_code=status.HTTP_201_CREATED,
    response_model=SignatureOut,
    responses=PROBLEMS,
    dependencies=[WriteRateLimit],
    summary="Save a drawn or typed signature",
)
async def create_signature(
    body: SignatureCreate, user: CurrentUser, svc: SignatureServiceDep
) -> SignatureOut:
    signature = await svc.create(user, SignatureKind(body.kind), body.data())
    return SignatureOut.of(signature)


@router.delete(
    "/signatures/{signature_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=PROBLEMS,
    summary="Delete a saved signature (placed copies stay on their documents)",
)
async def delete_signature(
    signature_id: uuid.UUID, user: CurrentUser, svc: SignatureServiceDep
) -> Response:
    await svc.delete(user, signature_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@search_router.get(
    "/search",
    response_model=SearchOut,
    responses=PROBLEMS,
    summary="Search document names and text (OCR included), with page snippets",
)
async def search(
    user: CurrentUser,
    svc: SearchServiceDep,
    q: Annotated[str, Query(min_length=2, max_length=200)],
    workspace_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> SearchOut:
    results = await svc.search(user, q, workspace_id=workspace_id, limit=limit)
    return SearchOut(
        query=q,
        documents=[
            DocumentHit(**DocumentOut.from_doc(h.document).model_dump(), score=round(h.score, 3))
            for h in results.documents
        ],
        pages=[
            PageHitOut(
                document_id=p.document_id,
                document_name=p.document_name,
                page_number=p.page_number,
                snippet=p.snippet.text,
                highlights=p.snippet.highlights,
            )
            for p in results.pages
        ],
    )
