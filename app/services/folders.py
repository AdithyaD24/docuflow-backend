"""Folder tree operations (spec §7: tree ops; move = PATCH parent_id)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.db.uuid7 import uuid7
from app.models import Folder, User
from app.permissions import Action, authorize
from app.permissions.resolver import load_workspace_grants
from app.repositories.documents import DocumentRepository
from app.repositories.sql import SqlUnitOfWork

_UNSET = object()


class FolderService:
    def __init__(self, *, repo: DocumentRepository, uow: SqlUnitOfWork) -> None:
        self.repo = repo
        self.uow = uow

    async def _authorize(self, actor: User, workspace_id: uuid.UUID, action: Action) -> None:
        grants = await load_workspace_grants(
            self.repo.session, user_id=actor.id, workspace_id=workspace_id
        )
        authorize(grants, action, resource="workspace")

    async def _live_folder(self, folder_id: uuid.UUID) -> Folder:
        folder = await self.repo.get_folder(folder_id)
        if folder is None or folder.deleted_at is not None:
            raise NotFoundError("Folder not found", code="folder_not_found")
        return folder

    async def _folder_for(self, actor: User, folder_id: uuid.UUID, action: Action) -> Folder:
        folder = await self.repo.get_folder(folder_id)
        if folder is None or folder.deleted_at is not None:
            raise NotFoundError("Folder not found", code="folder_not_found")
        grants = await load_workspace_grants(
            self.repo.session, user_id=actor.id, workspace_id=folder.workspace_id
        )
        authorize(grants, action, resource="folder")
        return folder

    async def _check_parent(self, workspace_id: uuid.UUID, parent_id: uuid.UUID | None) -> None:
        if parent_id is None:
            return
        parent = await self._live_folder(parent_id)
        if parent.workspace_id != workspace_id:
            raise NotFoundError("Folder not found", code="folder_not_found")

    async def list_folders(
        self, actor: User, workspace_id: uuid.UUID, parent_id: uuid.UUID | None
    ) -> list[Folder]:
        await self._authorize(actor, workspace_id, Action.WORKSPACE_READ)
        await self._check_parent(workspace_id, parent_id)
        return await self.repo.list_folders(workspace_id, parent_id)

    async def create(
        self, actor: User, *, workspace_id: uuid.UUID, parent_id: uuid.UUID | None, name: str
    ) -> Folder:
        await self._authorize(actor, workspace_id, Action.WORKSPACE_CREATE_CONTENT)
        await self._check_parent(workspace_id, parent_id)
        if await self.repo.folder_name_taken(workspace_id, parent_id, name):
            raise ConflictError("A folder with that name already exists here", code="name_taken")
        folder = Folder(
            id=uuid7(),
            workspace_id=workspace_id,
            parent_id=parent_id,
            name=name,
            created_by=actor.id,
            deleted_at=None,
        )
        await self.repo.add(folder)
        await self.uow.commit()
        return folder

    async def update(
        self,
        actor: User,
        folder_id: uuid.UUID,
        *,
        name: str | None,
        parent_id: uuid.UUID | None,
        move: bool,
    ) -> Folder:
        folder = await self._folder_for(actor, folder_id, Action.WORKSPACE_CREATE_CONTENT)
        new_parent = parent_id if move else folder.parent_id
        new_name = name if name is not None else folder.name
        if move and parent_id is not None:
            await self._check_parent(folder.workspace_id, parent_id)
            if folder.id in await self.repo.folder_ancestors(parent_id):
                raise BadRequestError("A folder can't be moved inside itself", code="folder_cycle")
        if (new_parent, new_name) != (folder.parent_id, folder.name) and (
            await self.repo.folder_name_taken(
                folder.workspace_id, new_parent, new_name, exclude=folder.id
            )
        ):
            raise ConflictError("A folder with that name already exists here", code="name_taken")
        folder.parent_id = new_parent
        folder.name = new_name
        await self.uow.commit()
        return folder

    async def delete(self, actor: User, folder_id: uuid.UUID) -> None:
        folder = await self._folder_for(actor, folder_id, Action.WORKSPACE_CREATE_CONTENT)
        if await self.repo.folder_has_children(folder.id):
            raise ConflictError(
                "Move or delete the folder's contents first", code="folder_not_empty"
            )
        folder.deleted_at = datetime.now(UTC)
        await self.uow.commit()
