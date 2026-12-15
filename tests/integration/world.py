"""Shared integration helpers: a real API on real Postgres and object storage, with job
dispatch and realtime events recorded instead of sent."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.uuid7 import uuid7
from app.models import DocumentPermission
from app.models.enums import DocumentRole
from app.worker.pipelines.ingest import IngestRun
from app.worker.tasks.ingest import default_deps
from tests import pdf_factory as f
from tests.conftest import PASSWORD


@dataclass
class RecordingDispatcher:
    enqueued: list[uuid.UUID] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)
    questions: list[uuid.UUID] = field(default_factory=list)
    on_question: Callable[[uuid.UUID], None] | None = None

    def enqueue_ingest(self, job_id: uuid.UUID) -> str:
        self.enqueued.append(job_id)
        return f"task-{job_id}"

    def enqueue_pdf_op(self, job_id: uuid.UUID) -> str:
        self.enqueued.append(job_id)
        return f"task-{job_id}"

    def enqueue_ocr(self, job_id: uuid.UUID) -> str:
        self.enqueued.append(job_id)
        return f"task-{job_id}"

    def enqueue_ai(self, job_id: uuid.UUID) -> str:
        self.enqueued.append(job_id)
        return f"task-{job_id}"

    def enqueue_question(self, message_id: uuid.UUID) -> str:
        self.questions.append(message_id)
        if self.on_question is not None:
            self.on_question(message_id)  # answer at once, like a worker would
        return f"task-{message_id}"

    def revoke(self, celery_task_id: str) -> None:
        self.revoked.append(celery_task_id)


@dataclass
class RecordingEvents:
    """Stands in for Redis pub/sub: (channel, event type, payload) per published event."""

    sent: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    async def publish(self, channels: list[str], event_type: str, payload: dict[str, Any]) -> None:
        self.sent += [(c, event_type, payload) for c in channels]

    def types(self, channel: str | None = None) -> list[str]:
        return [t for c, t, _ in self.sent if channel is None or c == channel]


@dataclass
class Actor:
    id: str
    headers: dict[str, str]
    workspace_id: str  # personal workspace


@dataclass
class DocsWorld:
    api: httpx.AsyncClient
    dispatcher: RecordingDispatcher
    tmp: Path
    db: AsyncSession
    events: RecordingEvents

    async def user(self, name: str) -> Actor:
        email = f"{name}@example.com"
        r = await self.api.post(
            "/api/v1/auth/register", json={"email": email, "name": name, "password": PASSWORD}
        )
        assert r.status_code == 201, r.text
        login = await self.api.post(
            "/api/v1/auth/login", json={"email": email, "password": PASSWORD}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        ws = (await self.api.get("/api/v1/workspaces", headers=headers)).json()["items"][0]
        return Actor(r.json()["id"], headers, ws["id"])

    async def start_upload(
        self, who: Actor, data: bytes, *, name: str = "contract.pdf", **extra: object
    ) -> dict[str, object]:
        r = await self.api.post(
            "/api/v1/documents/uploads",
            json={"workspace_id": who.workspace_id, "name": name, "size_bytes": len(data)} | extra,
            headers=who.headers,
        )
        assert r.status_code == 201, r.text
        plan: dict[str, object] = r.json()
        return plan

    async def upload(
        self, who: Actor, data: bytes, *, name: str = "contract.pdf", ingest: bool = True
    ) -> tuple[str, str]:
        plan = await self.start_upload(who, data, name=name)
        assert plan["method"] == "PUT"
        async with httpx.AsyncClient() as raw:  # straight to object storage, not the API
            put = await raw.put(
                str(plan["url"]), content=data, headers={"Content-Type": "application/pdf"}
            )
        assert put.status_code == 200, put.text
        doc_id = str(plan["document_id"])
        done = await self.api.post(
            f"/api/v1/documents/uploads/{doc_id}/complete", headers=who.headers
        )
        assert done.status_code == 202, done.text
        job_id = done.json()["job_id"]
        if ingest:
            IngestRun(uuid.UUID(job_id), default_deps()).run()
        return doc_id, job_id

    def pdf(self, pages: int = 3, *, rotate_last: int = 0) -> bytes:
        path = self.tmp / f"{uuid.uuid4()}.pdf"
        return f.text_pdf(path, pages=pages, rotate_last=rotate_last).read_bytes()

    async def share(self, doc_id: str, who: Actor, role: DocumentRole, by: Actor) -> None:
        """Give `who` an explicit role on one document (sharing UI arrives in Phase 7)."""
        self.db.add(
            DocumentPermission(
                id=uuid7(),
                document_id=uuid.UUID(doc_id),
                user_id=uuid.UUID(who.id),
                permission=role,
                granted_by=uuid.UUID(by.id),
            )
        )
        await self.db.commit()
