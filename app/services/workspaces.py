"""Workspaces and membership. Every operation is authorized through the policy engine."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from app.core.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from app.db.uuid7 import uuid7
from app.models import Notification, User, Workspace, WorkspaceMember
from app.models.enums import WorkspaceRole
from app.permissions import Action, WorkspaceGrants, authorize
from app.repositories.interfaces import UnitOfWork, UserRepository, WorkspaceRepository
from app.schemas.pagination import decode_cursor, encode_cursor
from app.services.auth import normalize_email
from app.services.notifications import MEMBER_ADDED, NotificationRepository, Notifier


@dataclass(frozen=True, slots=True)
class WorkspaceView:
    workspace: Workspace
    my_role: WorkspaceRole


@dataclass(frozen=True, slots=True)
class MemberView:
    member: WorkspaceMember
    user: User


class WorkspaceService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        workspaces: WorkspaceRepository,
        users: UserRepository,
        notifications: NotificationRepository,
        notifier: Notifier,
    ) -> None:
        self.uow = uow
        self.workspaces = workspaces
        self.users = users
        self.notifications = notifications
        self.notifier = notifier

    async def _grants(self, actor: User, workspace_id: uuid.UUID) -> WorkspaceGrants:
        member = await self.workspaces.get_member(workspace_id, actor.id)
        return WorkspaceGrants(role=member.role if member else None)

    async def _authorized(
        self, actor: User, workspace_id: uuid.UUID, action: Action
    ) -> tuple[Workspace, WorkspaceGrants]:
        grants = await self._grants(actor, workspace_id)
        authorize(grants, action, resource="workspace")
        workspace = await self.workspaces.get(workspace_id)
        if workspace is None:  # membership rows cascade, so this is a race at most
            raise NotFoundError("Workspace not found", code="workspace_not_found")
        return workspace, grants

    async def create(self, actor: User, *, name: str) -> WorkspaceView:
        workspace = Workspace(id=uuid7(), name=name.strip(), owner_id=actor.id)
        await self.workspaces.add(workspace)
        await self.uow.flush()
        await self.workspaces.add_member(
            WorkspaceMember(workspace_id=workspace.id, user_id=actor.id, role=WorkspaceRole.OWNER)
        )
        await self.uow.commit()
        return WorkspaceView(workspace, WorkspaceRole.OWNER)

    async def list_for_user(
        self, actor: User, *, limit: int, cursor: str | None
    ) -> tuple[list[WorkspaceView], str | None]:
        rows = await self.workspaces.list_for_user(
            actor.id, limit=limit + 1, after=decode_cursor(cursor)
        )
        page = rows[:limit]
        next_cursor = encode_cursor(page[-1][0].id) if len(rows) > limit else None
        return [WorkspaceView(ws, role) for ws, role in page], next_cursor

    async def get(self, actor: User, workspace_id: uuid.UUID) -> WorkspaceView:
        workspace, grants = await self._authorized(actor, workspace_id, Action.WORKSPACE_READ)
        assert grants.role is not None  # noqa: S101 — authorize() guarantees membership
        return WorkspaceView(workspace, grants.role)

    async def list_members(
        self, actor: User, workspace_id: uuid.UUID, *, limit: int, cursor: str | None
    ) -> tuple[list[MemberView], str | None]:
        await self._authorized(actor, workspace_id, Action.WORKSPACE_READ)
        rows = await self.workspaces.list_members(
            workspace_id, limit=limit + 1, after=decode_cursor(cursor)
        )
        page = rows[:limit]
        next_cursor = encode_cursor(page[-1][1].id) if len(rows) > limit else None
        return [MemberView(m, u) for m, u in page], next_cursor

    async def add_member(
        self, actor: User, workspace_id: uuid.UUID, *, email: str, role: WorkspaceRole
    ) -> MemberView:
        workspace, grants = await self._authorized(
            actor, workspace_id, Action.WORKSPACE_MANAGE_MEMBERS
        )
        if role is WorkspaceRole.OWNER:
            raise BadRequestError(
                "A workspace has exactly one owner; ownership transfer is a separate action",
                code="cannot_assign_owner",
            )
        if role is WorkspaceRole.ADMIN and grants.role is not WorkspaceRole.OWNER:
            raise ForbiddenError("Only the owner can add admins", code="permission_denied")

        user = await self.users.get_by_email(normalize_email(email))
        if user is None or not user.is_active:
            raise NotFoundError("No DocuFlow account uses that email", code="user_not_found")
        if await self.workspaces.get_member(workspace_id, user.id) is not None:
            raise ConflictError("Already a member of this workspace", code="already_member")

        member = WorkspaceMember(workspace_id=workspace_id, user_id=user.id, role=role)
        await self.workspaces.add_member(member)
        note = Notification(
            id=uuid7(),
            user_id=user.id,
            type=MEMBER_ADDED,
            payload={
                "workspace_id": str(workspace.id),
                "workspace_name": workspace.name,
                "role": role.value,
                "actor": {"id": str(actor.id), "name": actor.name},
            },
            read_at=None,
            created_at=datetime.now(UTC),
        )
        await self.notifications.add(note)
        await self.uow.commit()
        await self.notifier.deliver([note], {user.id: user})
        return MemberView(member, user)

    async def remove_member(self, actor: User, workspace_id: uuid.UUID, user_id: uuid.UUID) -> None:
        grants = await self._grants(actor, workspace_id)
        if user_id == actor.id:
            authorize(grants, Action.WORKSPACE_READ, resource="workspace")  # must be a member
            if grants.role is WorkspaceRole.OWNER:
                raise ConflictError(
                    "The owner can't leave their workspace", code="owner_cannot_leave"
                )
            target = await self.workspaces.get_member(workspace_id, actor.id)
        else:
            authorize(grants, Action.WORKSPACE_MANAGE_MEMBERS, resource="workspace")
            target = await self.workspaces.get_member(workspace_id, user_id)
            if target is None:
                raise NotFoundError("Member not found", code="member_not_found")
            if target.role is WorkspaceRole.OWNER:
                raise ForbiddenError("The owner can't be removed", code="permission_denied")
            if target.role is WorkspaceRole.ADMIN and grants.role is not WorkspaceRole.OWNER:
                raise ForbiddenError("Only the owner can remove admins", code="permission_denied")
        if target is not None:
            await self.workspaces.remove_member(target)
            await self.uow.commit()
