"""Sharing (spec §7 "Sharing", §11, Phase 7): invitations by email with roles, share links with
password and expiry, guest viewing through a link, and the activity feed.

- Managing access needs `document.share` (the owner, workspace owners/admins). Nobody can hand
  out `owner`, and an editor invite can't exceed the inviter's own level (it can't anyway:
  only owner-level people manage access).
- An invitation to an address without an account is stored with `email` and claimed when that
  address is *verified* (`claim_invitations`), never at sign-up, so typing someone else's
  address at registration gets nothing.
- Link tokens are 256-bit, shown once and stored as SHA-256. Opening a link while signed in
  grants its role to that person, tied to the link: revoking the link removes those grants.
  Guests get a short-lived share token instead (JWT, purpose `share`) and every request checks
  that the link is still live.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.config import Settings
from app.core.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    UnauthorizedError,
)
from app.core.security import (
    InvalidTokenError,
    TokenPurpose,
    create_token,
    decode_token,
    generate_opaque_token,
    hash_opaque_token,
    hash_password,
    verify_password,
)
from app.db.uuid7 import uuid7
from app.models import ActivityLog, Document, DocumentPermission, Notification, ShareLink, User
from app.models.enums import DocumentRole, DocumentStatus, ShareLinkRole
from app.permissions import Action, authorize
from app.permissions.policy import DOCUMENT_ROLE_LEVEL, SHARE_LINK_ROLE_LEVEL
from app.permissions.resolver import load_document_grants, load_workspace_grants
from app.repositories.documents import DocumentRepository
from app.repositories.sharing import SharingRepository
from app.repositories.sql import SqlUnitOfWork, SqlUserRepository
from app.schemas.pagination import decode_keyset, encode_keyset
from app.services.notifications import DOCUMENT_SHARED, Notifier, render_invitation

SAFE_METADATA_KEYS = frozenset(
    {"name", "version", "page_count", "job_type", "role", "email", "flatten", "from", "to"}
)


@dataclass(frozen=True, slots=True)
class AccessList:
    document: Document
    owner: User | None
    permissions: list[tuple[DocumentPermission, User | None]]
    links: list[ShareLink]


@dataclass(frozen=True, slots=True)
class CreatedLink:
    link: ShareLink
    token: str


@dataclass(frozen=True, slots=True)
class LinkInfo:
    document_name: str
    role: ShareLinkRole
    requires_password: bool
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class Opened:
    document_id: uuid.UUID
    document_name: str
    role: ShareLinkRole
    guest_token: str | None  # None: the signed-in person now has access as a member
    expires_in: int | None


@dataclass(frozen=True, slots=True)
class GuestSession:
    link: ShareLink
    document: Document


@dataclass(frozen=True, slots=True)
class ActivityItem:
    entry: ActivityLog
    actor: User | None


def _now() -> datetime:
    return datetime.now(UTC)


def _live(link: ShareLink, now: datetime) -> bool:
    return link.revoked_at is None and (link.expires_at is None or link.expires_at > now)


def safe_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    """Activity metadata shown to collaborators: no internal ids, keys or IPs."""
    return {k: v for k, v in raw.items() if k in SAFE_METADATA_KEYS}


class SharingService:
    def __init__(
        self,
        *,
        settings: Settings,
        repo: SharingRepository,
        documents: DocumentRepository,
        users: SqlUserRepository,
        uow: SqlUnitOfWork,
        notifier: Notifier,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.documents = documents
        self.users = users
        self.uow = uow
        self.notifier = notifier

    async def _manage(self, actor: User, document_id: uuid.UUID) -> Document:
        grants = await load_document_grants(
            self.repo.session, user_id=actor.id, document_id=document_id
        )
        authorize(grants, Action.DOCUMENT_READ, resource="document")
        authorize(grants, Action.DOCUMENT_SHARE, resource="document")
        doc = await self.documents.get(document_id)
        if doc is None:
            raise NotFoundError("Document not found", code="document_not_found")
        return doc

    async def _log(
        self,
        action: str,
        doc: Document,
        actor_id: uuid.UUID | None,
        ip: str | None,
        **meta: Any,
    ) -> None:
        await self.documents.log(
            action=action,
            actor_id=actor_id,
            workspace_id=doc.workspace_id,
            document_id=doc.id,
            ip=ip,
            metadata=meta,
        )

    # ------------------------------------------------------------ people

    async def access(self, actor: User, document_id: uuid.UUID) -> AccessList:
        doc = await self._manage(actor, document_id)
        return AccessList(
            document=doc,
            owner=await self.users.get(doc.owner_id),
            permissions=await self.repo.permissions(doc.id),
            links=await self.repo.links(doc.id),
        )

    async def invite(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        email: str,
        role: DocumentRole,
        expires_at: datetime | None,
        ip: str | None,
    ) -> tuple[DocumentPermission, User | None]:
        from app.services.auth import normalize_email  # noqa: PLC0415 — avoid an import cycle

        if role is DocumentRole.OWNER:
            raise BadRequestError("Ownership can't be shared", code="cannot_assign_owner")
        if expires_at is not None and expires_at <= _now():
            raise BadRequestError("The expiry is in the past", code="expired")
        doc = await self._manage(actor, document_id)
        address = normalize_email(email)
        user = await self.users.get_by_email(address)
        if user is not None and user.id in (actor.id, doc.owner_id):
            raise ConflictError("They already have access", code="already_has_access")

        if user is not None and user.is_active:
            perm = await self.repo.permission_for_user(doc.id, user.id)
            if perm is not None and perm.share_link_id is None:
                raise ConflictError("Already shared with this person", code="already_shared")
            if perm is None:
                perm = DocumentPermission(id=uuid7(), document_id=doc.id, user_id=user.id)
                self.repo.add(perm)
            perm.permission = role
            perm.email = None
            perm.granted_by = actor.id
            perm.expires_at = expires_at
            perm.share_link_id = None  # an explicit invitation outlives the link
            note = Notification(
                id=uuid7(),
                user_id=user.id,
                type=DOCUMENT_SHARED,
                payload={
                    "document_id": str(doc.id),
                    "document_name": doc.name,
                    "role": role.value,
                    "actor": {"id": str(actor.id), "name": actor.name},
                },
                read_at=None,
                created_at=_now(),
            )
            self.repo.session.add(note)
            await self._log("document.shared", doc, actor.id, ip, role=role.value)
            await self.uow.commit()
            await self.notifier.deliver([note], {user.id: user})
            return perm, user

        if await self.repo.pending_invite(doc.id, address) is not None:
            raise ConflictError("An invitation is already pending", code="already_invited")
        perm = DocumentPermission(
            id=uuid7(),
            document_id=doc.id,
            user_id=None,
            email=address,
            permission=role,
            granted_by=actor.id,
            expires_at=expires_at,
        )
        self.repo.add(perm)
        await self._log("document.invited", doc, actor.id, ip, role=role.value, email=address)
        await self.uow.commit()
        subject, body = render_invitation(
            actor=actor.name,
            document_name=doc.name,
            role=role.value,
            email=address,
            frontend_url=self.settings.frontend_url,
        )
        await self.notifier.send_email(to=address, subject=subject, body=body)
        return perm, None

    async def change_role(
        self,
        actor: User,
        document_id: uuid.UUID,
        permission_id: uuid.UUID,
        *,
        role: DocumentRole,
        ip: str | None,
    ) -> tuple[DocumentPermission, User | None]:
        if role is DocumentRole.OWNER:
            raise BadRequestError("Ownership can't be shared", code="cannot_assign_owner")
        doc = await self._manage(actor, document_id)
        perm = await self.repo.get_permission(permission_id, for_update=True)
        if perm is None or perm.document_id != doc.id:
            raise NotFoundError("Not found", code="permission_not_found")
        before = perm.permission
        perm.permission = role
        perm.share_link_id = None  # changed by hand: no longer tied to the link
        await self._log(
            "document.permission_changed",
            doc,
            actor.id,
            ip,
            **{"from": before.value, "to": role.value},
        )
        await self.uow.commit()
        user = await self.users.get(perm.user_id) if perm.user_id else None
        return perm, user

    async def remove(
        self, actor: User, document_id: uuid.UUID, permission_id: uuid.UUID, *, ip: str | None
    ) -> None:
        perm = await self.repo.get_permission(permission_id, for_update=True)
        if perm is not None and perm.user_id == actor.id and perm.document_id == document_id:
            # Anyone may leave a document shared with them.
            doc = await self.documents.get(document_id)
            await self.repo.delete_permission(perm)
            if doc is not None:
                await self._log("document.left", doc, actor.id, ip)
            await self.uow.commit()
            return
        doc = await self._manage(actor, document_id)
        if perm is None or perm.document_id != doc.id:
            raise NotFoundError("Not found", code="permission_not_found")
        await self.repo.delete_permission(perm)
        await self._log("document.unshared", doc, actor.id, ip, role=perm.permission.value)
        await self.uow.commit()

    async def claim_invitations(self, user: User) -> list[uuid.UUID]:
        """Called once the user's email is verified. Returns the documents now shared."""
        if user.email_verified_at is None:
            return []
        return await self.repo.claim_invitations(user.id, user.email)

    # ------------------------------------------------------------ links

    async def create_link(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        role: ShareLinkRole,
        password: str | None,
        expires_at: datetime | None,
        ip: str | None,
    ) -> CreatedLink:
        if expires_at is not None and expires_at <= _now():
            raise BadRequestError("The expiry is in the past", code="expired")
        doc = await self._manage(actor, document_id)
        token = generate_opaque_token()
        link = ShareLink(
            id=uuid7(),
            document_id=doc.id,
            token_hash=hash_opaque_token(token),
            permission=role,
            password_hash=hash_password(password) if password else None,
            expires_at=expires_at,
            revoked_at=None,
            created_by=actor.id,
        )
        self.repo.add(link)
        await self._log(
            "share_link.created", doc, actor.id, ip, role=role.value, has_password=bool(password)
        )
        await self.uow.commit()
        return CreatedLink(link, token)

    async def revoke_link(
        self, actor: User, document_id: uuid.UUID, link_id: uuid.UUID, *, ip: str | None
    ) -> ShareLink:
        doc = await self._manage(actor, document_id)
        link = await self.repo.get_link(link_id, for_update=True)
        if link is None or link.document_id != doc.id:
            raise NotFoundError("Link not found", code="link_not_found")
        if link.revoked_at is None:
            link.revoked_at = _now()
            removed = await self.repo.drop_link_grants(link.id)
            await self._log("share_link.revoked", doc, actor.id, ip, removed_grants=removed)
            await self.uow.commit()
        return link

    async def _resolve(self, token: str) -> tuple[ShareLink, Document]:
        gone = NotFoundError("This link doesn't work anymore", code="link_not_found")
        link = await self.repo.link_by_hash(hash_opaque_token(token))
        if link is None or not _live(link, _now()):
            raise gone
        doc = await self.documents.get(link.document_id)
        if doc is None or doc.deleted_at is not None:
            raise gone
        return link, doc

    async def link_info(self, token: str) -> LinkInfo:
        link, doc = await self._resolve(token)
        return LinkInfo(doc.name, link.permission, link.password_hash is not None, link.expires_at)

    async def open_link(
        self, token: str, *, password: str | None, user: User | None, ip: str | None
    ) -> Opened:
        link, doc = await self._resolve(token)
        if link.password_hash is not None and not verify_password(
            password or "", link.password_hash
        ):
            await self._log("share_link.password_failed", doc, user.id if user else None, ip)
            await self.uow.commit()
            raise UnauthorizedError("Wrong password", code="wrong_password")

        if user is not None:
            await self._grant_member(link, doc, user)
            await self._log("share_link.opened", doc, user.id, ip, role=link.permission.value)
            await self.uow.commit()
            return Opened(doc.id, doc.name, link.permission, None, None)

        ttl = self.settings.share_session_ttl_seconds
        if link.expires_at is not None:
            ttl = max(1, min(ttl, int((link.expires_at - _now()).total_seconds())))
        guest, _ = create_token(
            self.settings,
            subject=link.id,
            purpose=TokenPurpose.SHARE,
            ttl_seconds=ttl,
            extra={"doc": str(doc.id)},
        )
        await self._log("share_link.opened", doc, None, ip, role=link.permission.value)
        await self.uow.commit()
        return Opened(doc.id, doc.name, link.permission, guest, ttl)

    async def _grant_member(self, link: ShareLink, doc: Document, user: User) -> None:
        """Give `user` the link's role unless they already have as much (or more)."""
        grants = await load_document_grants(self.repo.session, user_id=user.id, document_id=doc.id)
        if grants.level >= SHARE_LINK_ROLE_LEVEL[link.permission]:
            return
        perm = await self.repo.permission_for_user(doc.id, user.id)
        role = DocumentRole(link.permission.value)
        if perm is None:
            self.repo.add(
                DocumentPermission(
                    id=uuid7(),
                    document_id=doc.id,
                    user_id=user.id,
                    permission=role,
                    granted_by=link.created_by,
                    expires_at=link.expires_at,
                    share_link_id=link.id,
                )
            )
        elif DOCUMENT_ROLE_LEVEL[perm.permission] < SHARE_LINK_ROLE_LEVEL[link.permission]:
            perm.permission = role
            perm.share_link_id = link.id
            perm.expires_at = link.expires_at

    async def guest(self, share_token: str | None) -> GuestSession:
        """Validate a guest's share token and that its link is still live."""
        denied = UnauthorizedError("Open the share link again", code="share_session_invalid")
        if not share_token:
            raise denied
        try:
            claims = decode_token(self.settings, share_token, purpose=TokenPurpose.SHARE)
        except InvalidTokenError as exc:
            raise denied from exc
        link = await self.repo.get_link(claims.subject)
        if (
            link is None
            or not _live(link, _now())
            or str(link.document_id) != claims.extra.get("doc")
        ):
            raise denied
        doc = await self.documents.get(link.document_id)
        if doc is None or doc.deleted_at is not None:
            raise denied
        if doc.status is not DocumentStatus.READY or doc.current_version_id is None:
            raise ConflictError("The document is not ready yet", code="document_not_ready")
        return GuestSession(link, doc)

    # ------------------------------------------------------------ activity

    async def document_activity(
        self, actor: User, document_id: uuid.UUID, *, cursor: str | None, limit: int
    ) -> tuple[list[ActivityItem], str | None]:
        grants = await load_document_grants(
            self.repo.session, user_id=actor.id, document_id=document_id
        )
        authorize(grants, Action.DOCUMENT_READ, resource="document")
        authorize(grants, Action.DOCUMENT_EDIT, resource="document")
        return await self._page(document_id=document_id, cursor=cursor, limit=limit)

    async def workspace_activity(
        self, actor: User, workspace_id: uuid.UUID, *, cursor: str | None, limit: int
    ) -> tuple[list[ActivityItem], str | None]:
        grants = await load_workspace_grants(
            self.repo.session, user_id=actor.id, workspace_id=workspace_id
        )
        authorize(grants, Action.WORKSPACE_READ, resource="workspace")
        authorize(grants, Action.WORKSPACE_MANAGE_MEMBERS, resource="workspace")  # admins
        return await self._page(workspace_id=workspace_id, cursor=cursor, limit=limit)

    async def _page(
        self,
        *,
        document_id: uuid.UUID | None = None,
        workspace_id: uuid.UUID | None = None,
        cursor: str | None,
        limit: int,
    ) -> tuple[list[ActivityItem], str | None]:
        raw = decode_keyset(cursor, size=2)
        before = None
        if raw is not None:
            try:
                before = (datetime.fromisoformat(raw[0]), uuid.UUID(raw[1]))
            except ValueError as exc:
                raise BadRequestError("Invalid pagination cursor", code="invalid_cursor") from exc
        rows = await self.repo.activity(
            document_id=document_id, workspace_id=workspace_id, before=before, limit=limit + 1
        )
        page = rows[:limit]
        next_cursor = (
            encode_keyset([page[-1][0].created_at, page[-1][0].id]) if len(rows) > limit else None
        )
        return [ActivityItem(a, u) for a, u in page], next_cursor


def link_expiry(days: int | None) -> datetime | None:
    return _now() + timedelta(days=days) if days else None
