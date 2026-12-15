"""Sharing (Phase 7): who has access, invitations, share links, guest viewing, activity."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Response, status

from app.api.deps import (
    AnnotationServiceDep,
    ClientInfoDep,
    CurrentUser,
    DocumentServiceDep,
    LimitDep,
    OptionalUser,
    ShareLinkRateLimit,
    SharingServiceDep,
    WriteRateLimit,
)
from app.models.enums import DocumentRole, ShareLinkRole
from app.permissions import Level
from app.schemas.annotation import AnnotationList, ThreadOut
from app.schemas.common import Page, Problem
from app.schemas.document import DocumentDetailOut, DocumentOut, PageOut, VersionOut, ViewSourceOut
from app.schemas.sharing import (
    AccessOut,
    ActivityOut,
    InviteCreate,
    LinkInfoOut,
    LinkOpen,
    LinkOpenedOut,
    LinkToken,
    PermissionOut,
    PermissionUpdate,
    PersonOut,
    ShareLinkCreate,
    ShareLinkCreated,
    ShareLinkOut,
)
from app.services.sharing import safe_metadata

router = APIRouter(tags=["sharing"])
PROBLEMS: dict[int | str, dict[str, object]] = {
    s: {"model": Problem} for s in (400, 401, 403, 404, 409, 422, 429)
}
ShareToken = Annotated[str | None, Header(alias="X-Share-Token")]


# ------------------------------------------------------------------ access management


@router.get(
    "/documents/{document_id}/access",
    response_model=AccessOut,
    responses=PROBLEMS,
    summary="People and links with access (owner and workspace admins)",
)
async def get_access(
    document_id: uuid.UUID, user: CurrentUser, svc: SharingServiceDep
) -> AccessOut:
    acl = await svc.access(user, document_id)
    return AccessOut(
        owner=PersonOut.of(acl.owner) if acl.owner else None,
        people=[PermissionOut.of(p, u) for p, u in acl.permissions],
        links=[ShareLinkOut.of(link) for link in acl.links],
    )


@router.post(
    "/documents/{document_id}/permissions",
    status_code=status.HTTP_201_CREATED,
    response_model=PermissionOut,
    responses=PROBLEMS,
    dependencies=[WriteRateLimit],
    summary="Share with someone by email (people without an account get an invitation)",
)
async def invite(
    document_id: uuid.UUID,
    body: InviteCreate,
    user: CurrentUser,
    svc: SharingServiceDep,
    client: ClientInfoDep,
) -> PermissionOut:
    perm, person = await svc.invite(
        user,
        document_id,
        email=str(body.email),
        role=DocumentRole(body.role),
        expires_at=body.expires_at,
        ip=client.ip,
    )
    return PermissionOut.of(perm, person)


@router.patch(
    "/documents/{document_id}/permissions/{permission_id}",
    response_model=PermissionOut,
    responses=PROBLEMS,
    summary="Change someone's role",
)
async def change_role(
    document_id: uuid.UUID,
    permission_id: uuid.UUID,
    body: PermissionUpdate,
    user: CurrentUser,
    svc: SharingServiceDep,
    client: ClientInfoDep,
) -> PermissionOut:
    perm, person = await svc.change_role(
        user, document_id, permission_id, role=DocumentRole(body.role), ip=client.ip
    )
    return PermissionOut.of(perm, person)


@router.delete(
    "/documents/{document_id}/permissions/{permission_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=PROBLEMS,
    summary="Remove access (or leave a document shared with you)",
)
async def remove_access(
    document_id: uuid.UUID,
    permission_id: uuid.UUID,
    user: CurrentUser,
    svc: SharingServiceDep,
    client: ClientInfoDep,
) -> Response:
    await svc.remove(user, document_id, permission_id, ip=client.ip)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/documents/{document_id}/share-links",
    status_code=status.HTTP_201_CREATED,
    response_model=ShareLinkCreated,
    responses=PROBLEMS,
    dependencies=[WriteRateLimit],
    summary="Create a share link (the token is returned once)",
)
async def create_link(
    document_id: uuid.UUID,
    body: ShareLinkCreate,
    user: CurrentUser,
    svc: SharingServiceDep,
    client: ClientInfoDep,
) -> ShareLinkCreated:
    made = await svc.create_link(
        user,
        document_id,
        role=ShareLinkRole(body.role),
        password=body.password,
        expires_at=body.expires_at,
        ip=client.ip,
    )
    return ShareLinkCreated(**ShareLinkOut.of(made.link).model_dump(), token=made.token)


@router.delete(
    "/documents/{document_id}/share-links/{link_id}",
    response_model=ShareLinkOut,
    responses=PROBLEMS,
    summary="Revoke a link; access people gained through it ends too",
)
async def revoke_link(
    document_id: uuid.UUID,
    link_id: uuid.UUID,
    user: CurrentUser,
    svc: SharingServiceDep,
    client: ClientInfoDep,
) -> ShareLinkOut:
    return ShareLinkOut.of(await svc.revoke_link(user, document_id, link_id, ip=client.ip))


# ------------------------------------------------------------------ opening links

# The token travels in the body, never the URL: the app's share URL is `/s#<token>`, so it
# stays out of server and proxy logs (backend D-059).


@router.post(
    "/share/info",
    response_model=LinkInfoOut,
    responses=PROBLEMS,
    dependencies=[ShareLinkRateLimit],
    summary="What a share link opens (before asking for its password)",
)
async def link_info(body: LinkToken, svc: SharingServiceDep) -> LinkInfoOut:
    info = await svc.link_info(body.token)
    return LinkInfoOut(
        document_name=info.document_name,
        role=info.role.value,
        requires_password=info.requires_password,
        expires_at=info.expires_at,
    )


@router.post(
    "/share/open",
    response_model=LinkOpenedOut,
    responses=PROBLEMS,
    dependencies=[ShareLinkRateLimit],
    summary="Open a share link: signed in → access is granted; guest → a share token",
)
async def open_link(
    body: LinkOpen, user: OptionalUser, svc: SharingServiceDep, client: ClientInfoDep
) -> LinkOpenedOut:
    opened = await svc.open_link(body.token, password=body.password, user=user, ip=client.ip)
    return LinkOpenedOut(
        document_id=opened.document_id,
        document_name=opened.document_name,
        role=opened.role.value,
        mode="guest" if opened.guest_token else "member",
        share_token=opened.guest_token,
        expires_in=opened.expires_in,
    )


# ------------------------------------------------------------------ guest reads


@router.get(
    "/share/session/document",
    response_model=DocumentDetailOut,
    responses=PROBLEMS,
    summary="The shared document, for guests (X-Share-Token)",
)
async def guest_document(
    sharing: SharingServiceDep, docs: DocumentServiceDep, share_token: ShareToken = None
) -> DocumentDetailOut:
    session = await sharing.guest(share_token)
    level = Level.COMMENTER if session.link.permission is ShareLinkRole.COMMENTER else Level.VIEWER
    detail = await docs.detail_of(session.document, level)
    base = DocumentOut.from_doc(detail.document).model_dump()
    return DocumentDetailOut(
        **base,
        # Guests can only read, whatever the link's role: commenting needs an account.
        my_permission="viewer",
        current_version=VersionOut.from_version(detail.version) if detail.version else None,
        pages=[
            PageOut.from_page(p, docs.thumbnail_for(p) if p.thumbnail_key else None)
            for p in detail.pages
        ],
    )


@router.get(
    "/share/session/view",
    response_model=ViewSourceOut,
    responses=PROBLEMS,
    summary="Inline URL of the shared document, for guests",
)
async def guest_view(
    response: Response,
    sharing: SharingServiceDep,
    docs: DocumentServiceDep,
    share_token: ShareToken = None,
) -> ViewSourceOut:
    session = await sharing.guest(share_token)
    v = await docs.view_source_of(session.document)
    response.headers["Cache-Control"] = "no-store"
    return ViewSourceOut(
        url=v.url, expires_in=v.expires_in, version_number=v.version_number, size_bytes=v.size_bytes
    )


@router.get(
    "/share/session/annotations",
    response_model=AnnotationList,
    responses=PROBLEMS,
    summary="Annotations on the shared document, for guests",
)
async def guest_annotations(
    sharing: SharingServiceDep, annotations: AnnotationServiceDep, share_token: ShareToken = None
) -> AnnotationList:
    from datetime import UTC, datetime  # noqa: PLC0415

    session = await sharing.guest(share_token)
    items = await annotations.annotations_of(session.document)
    return AnnotationList(items=items, synced_at=datetime.now(UTC))


@router.get(
    "/share/session/threads",
    response_model=list[ThreadOut],
    responses=PROBLEMS,
    summary="Comment threads on the shared document, for guests",
)
async def guest_threads(
    sharing: SharingServiceDep, annotations: AnnotationServiceDep, share_token: ShareToken = None
) -> list[ThreadOut]:
    session = await sharing.guest(share_token)
    return await annotations.threads_of(session.document, resolved=None)


# ------------------------------------------------------------------ activity


@router.get(
    "/documents/{document_id}/activity",
    response_model=Page[ActivityOut],
    responses=PROBLEMS,
    summary="What happened to a document (editors and above)",
)
async def document_activity(
    document_id: uuid.UUID,
    user: CurrentUser,
    svc: SharingServiceDep,
    limit: LimitDep,
    cursor: str | None = None,
) -> Page[ActivityOut]:
    items, next_cursor = await svc.document_activity(user, document_id, cursor=cursor, limit=limit)
    return Page(
        items=[
            ActivityOut.of(i.entry, i.actor, safe_metadata(i.entry.metadata_), with_ip=False)
            for i in items
        ],
        next_cursor=next_cursor,
    )


@router.get(
    "/workspaces/{workspace_id}/activity",
    response_model=Page[ActivityOut],
    responses=PROBLEMS,
    summary="Audit trail of a workspace (owners and admins)",
)
async def workspace_activity(
    workspace_id: uuid.UUID,
    user: CurrentUser,
    svc: SharingServiceDep,
    limit: LimitDep,
    cursor: str | None = None,
) -> Page[ActivityOut]:
    items, next_cursor = await svc.workspace_activity(
        user, workspace_id, cursor=cursor, limit=limit
    )
    return Page(
        items=[
            ActivityOut.of(i.entry, i.actor, dict(i.entry.metadata_), with_ip=True) for i in items
        ],
        next_cursor=next_cursor,
    )
