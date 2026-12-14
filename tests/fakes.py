"""In-memory implementations of the repository contracts (app/repositories/interfaces.py).

They let the real services and routers run end-to-end in unit tests without Postgres.
The SQL implementations are covered by tests/integration against a real database.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.models import Notification, RefreshToken, User, Workspace, WorkspaceMember
from app.models.enums import WorkspaceRole


def _stamp(obj: User | Workspace | WorkspaceMember | RefreshToken) -> None:
    now = datetime.now(UTC)
    if getattr(obj, "created_at", None) is None:
        obj.created_at = now
    if getattr(obj, "updated_at", None) is None:
        obj.updated_at = now


@dataclass
class FakeDB:
    users: dict[uuid.UUID, User] = field(default_factory=dict)
    tokens: dict[str, RefreshToken] = field(default_factory=dict)
    workspaces: dict[uuid.UUID, Workspace] = field(default_factory=dict)
    members: dict[tuple[uuid.UUID, uuid.UUID], WorkspaceMember] = field(default_factory=dict)
    notifications: dict[uuid.UUID, Notification] = field(default_factory=dict)
    commits: int = 0


class FakeUnitOfWork:
    def __init__(self, db: FakeDB) -> None:
        self.db = db

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.db.commits += 1


class FakeUserRepository:
    def __init__(self, db: FakeDB) -> None:
        self.db = db

    async def get(self, user_id: uuid.UUID) -> User | None:
        return self.db.users.get(user_id)

    async def get_by_email(self, email: str) -> User | None:
        # Mirrors CITEXT: case-insensitive.
        return next((u for u in self.db.users.values() if u.email.lower() == email.lower()), None)

    async def add(self, user: User) -> None:
        if any(u.email.lower() == user.email.lower() for u in self.db.users.values()):
            raise AssertionError("unique violation: users.email")
        _stamp(user)
        self.db.users[user.id] = user


class FakeRefreshTokenRepository:
    def __init__(self, db: FakeDB) -> None:
        self.db = db

    async def add(self, token: RefreshToken) -> None:
        _stamp(token)
        self.db.tokens[token.token_hash] = token

    async def get_by_hash_for_update(self, token_hash: str) -> RefreshToken | None:
        return self.db.tokens.get(token_hash)

    async def revoke_family(self, family_id: uuid.UUID, at: datetime) -> int:
        n = 0
        for t in self.db.tokens.values():
            if t.family_id == family_id and t.revoked_at is None:
                t.revoked_at = at
                n += 1
        return n

    async def revoke_all_for_user(self, user_id: uuid.UUID, at: datetime) -> int:
        n = 0
        for t in self.db.tokens.values():
            if t.user_id == user_id and t.revoked_at is None:
                t.revoked_at = at
                n += 1
        return n


class FakeWorkspaceRepository:
    def __init__(self, db: FakeDB) -> None:
        self.db = db

    async def add(self, workspace: Workspace) -> None:
        _stamp(workspace)
        self.db.workspaces[workspace.id] = workspace

    async def get(self, workspace_id: uuid.UUID) -> Workspace | None:
        return self.db.workspaces.get(workspace_id)

    async def add_member(self, member: WorkspaceMember) -> None:
        key = (member.workspace_id, member.user_id)
        if key in self.db.members:
            raise AssertionError("unique violation: workspace_members pk")
        _stamp(member)
        self.db.members[key] = member

    async def get_member(
        self, workspace_id: uuid.UUID, user_id: uuid.UUID
    ) -> WorkspaceMember | None:
        return self.db.members.get((workspace_id, user_id))

    async def remove_member(self, member: WorkspaceMember) -> None:
        self.db.members.pop((member.workspace_id, member.user_id), None)

    async def list_for_user(
        self, user_id: uuid.UUID, *, limit: int, after: uuid.UUID | None
    ) -> list[tuple[Workspace, WorkspaceRole]]:
        rows = sorted(
            (
                (self.db.workspaces[m.workspace_id], m.role)
                for m in self.db.members.values()
                if m.user_id == user_id
            ),
            key=lambda r: r[0].id,
        )
        return [r for r in rows if after is None or r[0].id > after][:limit]

    async def list_members(
        self, workspace_id: uuid.UUID, *, limit: int, after: uuid.UUID | None
    ) -> list[tuple[WorkspaceMember, User]]:
        rows = sorted(
            (
                (m, self.db.users[m.user_id])
                for m in self.db.members.values()
                if m.workspace_id == workspace_id
            ),
            key=lambda r: r[1].id,
        )
        return [r for r in rows if after is None or r[1].id > after][:limit]


@dataclass
class SentEmail:
    to: str
    subject: str
    body: str

    @property
    def token(self) -> str:
        return self.body.split("#token=", 1)[1].split()[0]


class FakeMailer:
    def __init__(self) -> None:
        self.sent: list[SentEmail] = []

    def send(self, *, to: str, subject: str, body: str) -> None:
        self.sent.append(SentEmail(to, subject, body))

    def last_to(self, to: str) -> SentEmail:
        return next(m for m in reversed(self.sent) if m.to == to)


class FakeNotificationRepository:
    def __init__(self, db: FakeDB) -> None:
        self.db = db

    async def add(self, note: Notification) -> None:
        if getattr(note, "created_at", None) is None:
            note.created_at = datetime.now(UTC)
        self.db.notifications[note.id] = note

    async def list_for_user(
        self, user_id: uuid.UUID, *, unread_only: bool, limit: int, before: uuid.UUID | None
    ) -> list[Notification]:
        rows = sorted(
            (
                n
                for n in self.db.notifications.values()
                if n.user_id == user_id
                and (not unread_only or n.read_at is None)
                and (before is None or n.id < before)
            ),
            key=lambda n: n.id,
            reverse=True,
        )
        return rows[:limit]

    async def unread_count(self, user_id: uuid.UUID) -> int:
        return sum(
            1 for n in self.db.notifications.values() if n.user_id == user_id and n.read_at is None
        )

    async def mark_read(
        self, user_id: uuid.UUID, ids: Sequence[uuid.UUID] | None, at: datetime
    ) -> int:
        changed = 0
        for n in self.db.notifications.values():
            if n.user_id == user_id and n.read_at is None and (ids is None or n.id in ids):
                n.read_at = at
                changed += 1
        return changed


@dataclass
class FakeEvents:
    """Stands in for Redis pub/sub: (channel, event type, payload) per published event."""

    sent: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    async def publish(self, channels: list[str], event_type: str, payload: dict[str, Any]) -> None:
        self.sent += [(c, event_type, payload) for c in channels]

    def types(self, channel: str | None = None) -> list[str]:
        return [t for c, t, _ in self.sent if channel is None or c == channel]
