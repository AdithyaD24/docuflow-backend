from __future__ import annotations

import uuid

from fastapi import APIRouter, status

from app.api.deps import CurrentUser, FolderServiceDep
from app.schemas.common import Problem
from app.schemas.document import FolderCreate, FolderOut, FolderUpdate

router = APIRouter(prefix="/folders", tags=["folders"])
PROBLEMS: dict[int | str, dict[str, object]] = {
    s: {"model": Problem} for s in (400, 401, 403, 404, 409, 422)
}


@router.get(
    "",
    response_model=list[FolderOut],
    responses=PROBLEMS,
    summary="Folders directly under a parent (omit parent_id for the workspace root)",
)
async def list_folders(
    workspace_id: uuid.UUID,
    user: CurrentUser,
    svc: FolderServiceDep,
    parent_id: uuid.UUID | None = None,
) -> list[FolderOut]:
    return [FolderOut.from_folder(f) for f in await svc.list_folders(user, workspace_id, parent_id)]


@router.post("", status_code=status.HTTP_201_CREATED, response_model=FolderOut, responses=PROBLEMS)
async def create_folder(body: FolderCreate, user: CurrentUser, svc: FolderServiceDep) -> FolderOut:
    folder = await svc.create(
        user, workspace_id=body.workspace_id, parent_id=body.parent_id, name=body.name
    )
    return FolderOut.from_folder(folder)


@router.patch(
    "/{folder_id}",
    response_model=FolderOut,
    responses=PROBLEMS,
    summary="Rename and/or move (send parent_id; null moves to the root)",
)
async def update_folder(
    folder_id: uuid.UUID, body: FolderUpdate, user: CurrentUser, svc: FolderServiceDep
) -> FolderOut:
    folder = await svc.update(
        user,
        folder_id,
        name=body.name,
        parent_id=body.parent_id,
        move="parent_id" in body.model_fields_set,
    )
    return FolderOut.from_folder(folder)


@router.delete(
    "/{folder_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=PROBLEMS,
    summary="Delete an empty folder",
)
async def delete_folder(folder_id: uuid.UUID, user: CurrentUser, svc: FolderServiceDep) -> None:
    await svc.delete(user, folder_id)
