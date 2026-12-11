from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import EmailStr, StringConstraints

from app.models.enums import WorkspaceRole
from app.schemas.common import APIModel
from app.services.workspaces import MemberView, WorkspaceView

WorkspaceName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class WorkspaceCreate(APIModel):
    name: WorkspaceName


class WorkspaceOut(APIModel):
    id: uuid.UUID
    name: str
    owner_id: uuid.UUID
    my_role: WorkspaceRole
    created_at: datetime

    @classmethod
    def from_view(cls, view: WorkspaceView) -> WorkspaceOut:
        ws = view.workspace
        return cls(
            id=ws.id,
            name=ws.name,
            owner_id=ws.owner_id,
            my_role=view.my_role,
            created_at=ws.created_at,
        )


class MemberAdd(APIModel):
    email: EmailStr
    role: WorkspaceRole


class MemberOut(APIModel):
    user_id: uuid.UUID
    email: str
    name: str
    role: WorkspaceRole
    joined_at: datetime

    @classmethod
    def from_view(cls, view: MemberView) -> MemberOut:
        return cls(
            user_id=view.user.id,
            email=view.user.email,
            name=view.user.name,
            role=view.member.role,
            joined_at=view.member.created_at,
        )
