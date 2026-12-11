from __future__ import annotations

import uuid

from fastapi import APIRouter, status

from app.api.deps import CurrentUser, LimitDep, WorkspaceServiceDep
from app.schemas.common import Page, Problem
from app.schemas.workspace import MemberAdd, MemberOut, WorkspaceCreate, WorkspaceOut

router = APIRouter(prefix="/workspaces", tags=["workspaces"])
PROBLEMS: dict[int | str, dict[str, object]] = {
    s: {"model": Problem} for s in (400, 401, 403, 404, 409, 422)
}


@router.get("", response_model=Page[WorkspaceOut], responses=PROBLEMS, summary="My workspaces")
async def list_workspaces(
    user: CurrentUser, svc: WorkspaceServiceDep, limit: LimitDep, cursor: str | None = None
) -> Page[WorkspaceOut]:
    views, next_cursor = await svc.list_for_user(user, limit=limit, cursor=cursor)
    return Page(items=[WorkspaceOut.from_view(v) for v in views], next_cursor=next_cursor)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=WorkspaceOut,
    responses=PROBLEMS,
    summary="Create a workspace (you become its owner)",
)
async def create_workspace(
    body: WorkspaceCreate, user: CurrentUser, svc: WorkspaceServiceDep
) -> WorkspaceOut:
    return WorkspaceOut.from_view(await svc.create(user, name=body.name))


@router.get("/{workspace_id}", response_model=WorkspaceOut, responses=PROBLEMS)
async def get_workspace(
    workspace_id: uuid.UUID, user: CurrentUser, svc: WorkspaceServiceDep
) -> WorkspaceOut:
    return WorkspaceOut.from_view(await svc.get(user, workspace_id))


@router.get("/{workspace_id}/members", response_model=Page[MemberOut], responses=PROBLEMS)
async def list_members(
    workspace_id: uuid.UUID,
    user: CurrentUser,
    svc: WorkspaceServiceDep,
    limit: LimitDep,
    cursor: str | None = None,
) -> Page[MemberOut]:
    views, next_cursor = await svc.list_members(user, workspace_id, limit=limit, cursor=cursor)
    return Page(items=[MemberOut.from_view(v) for v in views], next_cursor=next_cursor)


@router.post(
    "/{workspace_id}/members",
    status_code=status.HTTP_201_CREATED,
    response_model=MemberOut,
    responses=PROBLEMS,
    summary="Add an existing user by email (admins and the owner only)",
)
async def add_member(
    workspace_id: uuid.UUID, body: MemberAdd, user: CurrentUser, svc: WorkspaceServiceDep
) -> MemberOut:
    view = await svc.add_member(user, workspace_id, email=body.email, role=body.role)
    return MemberOut.from_view(view)


@router.delete(
    "/{workspace_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=PROBLEMS,
    summary="Remove a member, or leave the workspace by passing your own id",
)
async def remove_member(
    workspace_id: uuid.UUID, user_id: uuid.UUID, user: CurrentUser, svc: WorkspaceServiceDep
) -> None:
    await svc.remove_member(user, workspace_id, user_id)
