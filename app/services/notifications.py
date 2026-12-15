"""Notifications: the inbox API and post-commit delivery (in-app event + email).

Services create `Notification` rows inside their own transaction. After the commit they hand
the rows to `Notifier.deliver`, which publishes `notification.new` on `user:{id}` and, for the
types people expect in their mailbox (mentions, being added to a workspace), queues an email.
Delivery is best effort: the row is the source of truth and the inbox always shows it.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, Protocol
from urllib.parse import quote

import anyio

from app.core.logging import get_logger
from app.models import Notification, User
from app.realtime.events import notification_event, user_channel
from app.repositories.interfaces import UnitOfWork
from app.schemas.pagination import decode_cursor, encode_cursor
from app.services.gateways import EventPublisher
from app.services.mail import Mailer

log = get_logger(__name__)

MENTION = "comment.mention"
MEMBER_ADDED = "workspace.member_added"
DOCUMENT_SHARED = "document.shared"
MAX_SUBJECT = 150


class NotificationRepository(Protocol):
    async def add(self, note: Notification) -> None: ...
    async def list_for_user(
        self, user_id: uuid.UUID, *, unread_only: bool, limit: int, before: uuid.UUID | None
    ) -> Sequence[Notification]: ...
    async def unread_count(self, user_id: uuid.UUID) -> int: ...
    async def mark_read(
        self, user_id: uuid.UUID, ids: Sequence[uuid.UUID] | None, at: datetime
    ) -> int: ...


def _one_line(text: str, limit: int = MAX_SUBJECT) -> str:
    """Header-safe: no CR/LF (header injection), bounded length."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _actor(payload: Mapping[str, Any]) -> str:
    actor = payload.get("actor")
    return str(actor.get("name") or "Someone") if isinstance(actor, Mapping) else "Someone"


def render_email(note: Notification, frontend_url: str) -> tuple[str, str] | None:
    """Subject and plain-text body, or None for types that stay in-app only."""
    p = note.payload
    base = frontend_url.rstrip("/")
    if note.type == MENTION:
        doc = quote(str(p.get("document_id", "")), safe="")
        thread = quote(str(p.get("thread_id", "")), safe="")
        name = str(p.get("document_name") or "a document")
        subject = _one_line(f"{_actor(p)} mentioned you in {name}")
        body = (
            f"{_actor(p)} mentioned you in a comment on “{name}”:\n\n"
            f"  {p.get('excerpt', '')}\n\n"
            f"Open the conversation: {base}/d/{doc}?thread={thread}\n"
        )
        return subject, body
    if note.type == MEMBER_ADDED:
        ws = quote(str(p.get("workspace_id", "")), safe="")
        name = str(p.get("workspace_name") or "a workspace")
        role = str(p.get("role") or "member")
        subject = _one_line(f"{_actor(p)} added you to {name}")
        body = (
            f"{_actor(p)} added you to the workspace “{name}” as {role}.\n\n"
            f"Open it: {base}/?workspace={ws}\n"
        )
        return subject, body
    if note.type == DOCUMENT_SHARED:
        doc = quote(str(p.get("document_id", "")), safe="")
        name = str(p.get("document_name") or "a document")
        role = str(p.get("role") or "viewer")
        subject = _one_line(f"{_actor(p)} shared {name} with you")
        body = f"{_actor(p)} shared “{name}” with you ({role}).\n\nOpen it: {base}/d/{doc}\n"
        return subject, body
    return None


def render_invitation(
    *, actor: str, document_name: str, role: str, email: str, frontend_url: str
) -> tuple[str, str]:
    """Email to someone without an account yet. Access appears once they verify this email."""
    base = frontend_url.rstrip("/")
    subject = _one_line(f"{actor} shared {document_name} with you on DocuFlow")
    body = (
        f"{actor} shared “{_one_line(document_name, 200)}” with you ({role}).\n\n"
        f"Create your DocuFlow account with this address ({email}) to open it:\n"
        f"{base}/register?email={quote(email, safe='')}\n\n"
        "The document appears in your files once you verify your email address.\n"
    )
    return subject, body


class Notifier:
    def __init__(self, *, events: EventPublisher, mailer: Mailer, frontend_url: str) -> None:
        self.events = events
        self.mailer = mailer
        self.frontend_url = frontend_url

    async def deliver(
        self, notes: Sequence[Notification], recipients: Mapping[uuid.UUID, User | None]
    ) -> None:
        for note in notes:
            await self.events.publish(
                [user_channel(note.user_id)], "notification.new", notification_event(note)
            )
            user = recipients.get(note.user_id)
            email = render_email(note, self.frontend_url)
            if email is None or user is None or not user.is_active:
                continue
            subject, body = email
            try:
                # The Celery broker call is blocking I/O: keep it off the event loop.
                await anyio.to_thread.run_sync(
                    partial(self.mailer.send, to=user.email, subject=subject, body=body)
                )
            except Exception:
                log.warning("notification_email_failed", type=note.type)

    async def send_email(self, *, to: str, subject: str, body: str) -> None:
        """Best-effort email to an address with no account (invitations)."""
        try:
            await anyio.to_thread.run_sync(
                partial(self.mailer.send, to=to, subject=subject, body=body)
            )
        except Exception:
            log.warning("invitation_email_failed")


@dataclass(frozen=True, slots=True)
class Inbox:
    items: list[Notification]
    next_cursor: str | None
    unread_count: int


class NotificationService:
    def __init__(self, *, repo: NotificationRepository, uow: UnitOfWork) -> None:
        self.repo = repo
        self.uow = uow

    async def list(
        self, actor: User, *, unread_only: bool, limit: int, cursor: str | None
    ) -> Inbox:
        rows = await self.repo.list_for_user(
            actor.id, unread_only=unread_only, limit=limit + 1, before=decode_cursor(cursor)
        )
        page = list(rows[:limit])
        next_cursor = encode_cursor(page[-1].id) if len(rows) > limit else None
        return Inbox(page, next_cursor, await self.repo.unread_count(actor.id))

    async def mark_read(self, actor: User, ids: Sequence[uuid.UUID] | None) -> int:
        """Returns the unread count afterwards."""
        await self.repo.mark_read(actor.id, ids, datetime.now(UTC))
        await self.uow.commit()
        return await self.repo.unread_count(actor.id)
