"""Sharing, share links, guest access and activity (Phase 7)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import EmailStr, Field

from app.models import ActivityLog, DocumentPermission, ShareLink, User
from app.schemas.common import APIModel

GrantRole = Literal["viewer", "commenter", "editor"]
LinkRole = Literal["viewer", "commenter"]


class PersonOut(APIModel):
    id: uuid.UUID
    name: str
    email: str

    @classmethod
    def of(cls, u: User) -> PersonOut:
        return cls(id=u.id, name=u.name, email=u.email)


class PermissionOut(APIModel):
    id: uuid.UUID
    person: PersonOut | None = Field(description="null while the invitation is pending")
    email: str | None = Field(description="Invited address, for pending invitations")
    role: GrantRole
    expires_at: datetime | None
    via_link: bool = Field(description="Granted by opening a share link")
    created_at: datetime

    @classmethod
    def of(cls, p: DocumentPermission, u: User | None) -> PermissionOut:
        return cls(
            id=p.id,
            person=PersonOut.of(u) if u else None,
            email=p.email,
            role=p.permission.value,  # type: ignore[arg-type]
            expires_at=p.expires_at,
            via_link=p.share_link_id is not None,
            created_at=p.created_at,
        )


class ShareLinkOut(APIModel):
    id: uuid.UUID
    role: LinkRole
    has_password: bool
    expires_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime

    @classmethod
    def of(cls, link: ShareLink) -> ShareLinkOut:
        return cls(
            id=link.id,
            role=link.permission.value,
            has_password=link.password_hash is not None,
            expires_at=link.expires_at,
            revoked_at=link.revoked_at,
            created_at=link.created_at,
        )


class ShareLinkCreated(ShareLinkOut):
    token: str = Field(description="Shown once. The share URL is `<app>/s#<token>`.")


class AccessOut(APIModel):
    owner: PersonOut | None
    people: list[PermissionOut]
    links: list[ShareLinkOut]


class InviteCreate(APIModel):
    email: EmailStr
    role: GrantRole = "viewer"
    expires_at: datetime | None = None


class PermissionUpdate(APIModel):
    role: GrantRole


class ShareLinkCreate(APIModel):
    role: LinkRole = "viewer"
    password: str | None = Field(None, min_length=6, max_length=128)
    expires_at: datetime | None = None


class LinkToken(APIModel):
    token: str = Field(min_length=16, max_length=128)


class LinkOpen(LinkToken):
    password: str | None = Field(None, max_length=128)


class LinkInfoOut(APIModel):
    document_name: str
    role: LinkRole
    requires_password: bool
    expires_at: datetime | None


class LinkOpenedOut(APIModel):
    document_id: uuid.UUID
    document_name: str
    role: LinkRole
    mode: Literal["member", "guest"] = Field(
        description="member: you're signed in and now have access; guest: use share_token"
    )
    share_token: str | None = Field(None, description="Send as `X-Share-Token` (guests)")
    expires_in: int | None = None


class ActivityOut(APIModel):
    id: uuid.UUID
    action: str
    actor: PersonOut | None
    document_id: uuid.UUID | None
    metadata: dict[str, Any]
    ip: str | None = Field(None, description="Workspace activity only")
    created_at: datetime

    @classmethod
    def of(
        cls, a: ActivityLog, u: User | None, meta: dict[str, Any], *, with_ip: bool
    ) -> ActivityOut:
        return cls(
            id=a.id,
            action=a.action,
            actor=PersonOut.of(u) if u else None,
            document_id=a.document_id,
            metadata=meta,
            ip=str(a.ip) if with_ip and a.ip else None,
            created_at=a.created_at,
        )
