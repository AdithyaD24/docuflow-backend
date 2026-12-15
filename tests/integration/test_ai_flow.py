"""Phase 9 acceptance: chat answers cite the right pages; the app works with AI disabled.

The real API, database and object storage, with the deterministic fake model
(`AI_PROVIDER=fake`). Chat answers run synchronously when the API queues them and stream
through an in-memory stand-in for the Redis Stream.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from sqlalchemy import text

from app.ai.providers.fake import FakeProvider
from app.api import deps
from app.core.ai_quota import AIQuota
from app.core.config import Settings, get_settings
from app.db.session import sync_session
from app.models.enums import DocumentRole
from app.worker.pipelines.ai import AiDeps, AiJobRun, ChatRun
from app.worker.tasks.ingest import S3WorkerStorage
from tests import pdf_factory as f
from tests.integration.world import Actor, DocsWorld

pytestmark = pytest.mark.integration

PAGES = [
    ["Master Services Agreement", "Between Acme Corp and Globex Ltd."],
    [
        "Termination",
        "Either party may terminate this agreement.",
        "The notice period is 30 days in writing.",
    ],
    [
        "Contact",
        "Questions go to jane.doe@example.com or +1 415 555 0100.",
        "Invoice total: 1,200 EUR",
    ],
]


def url(path: str) -> str:
    return f"/api/v1{path}"


class MemoryChat:
    """The worker's ChatSink and the API's ChatStreamReader, sharing one in-memory log."""

    def __init__(self) -> None:
        self.log: dict[uuid.UUID, list[tuple[str, dict[str, Any]]]] = defaultdict(list)

    def emit(self, message_id: uuid.UUID, event: str, data: dict[str, Any]) -> None:
        self.log[message_id].append((event, json.loads(json.dumps(data, default=str))))

    async def events(
        self, message_id: uuid.UUID, *, max_wait: float
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        for item in self.log[message_id]:
            yield item


@dataclass
class AiWorld:
    world: DocsWorld
    deps: AiDeps
    quota: AIQuota
    usage: list[int] = field(default_factory=list)

    async def document(self, who: Actor, pages: list[list[str]] = PAGES) -> str:
        path = self.world.tmp / f"{uuid.uuid4()}.pdf"
        doc_id, _ = await self.world.upload(who, f.pages_pdf(path, pages).read_bytes())
        return doc_id

    async def finish(self, who: Actor, r: httpx.Response) -> dict[str, Any]:
        assert r.status_code == 202, r.text
        job_id = r.json()["job_id"]
        AiJobRun(uuid.UUID(job_id), self.deps).run()
        job = await self.world.api.get(url(f"/jobs/{job_id}"), headers=who.headers)
        body: dict[str, Any] = job.json()
        assert body["status"] == "succeeded", body
        return body


def ai_settings() -> Settings:
    return get_settings().model_copy(update={"ai_enabled": True, "ai_provider": "fake"})


@pytest.fixture
def ai(world: DocsWorld, app: FastAPI) -> AiWorld:
    settings = ai_settings()
    chat = MemoryChat()
    quota = AIQuota(
        FakeAsyncRedis(decode_responses=True), user_limit=10_000, workspace_limit=50_000
    )
    usage: list[int] = []
    ai_deps = AiDeps(
        settings=settings,
        session=sync_session,
        storage=S3WorkerStorage(),
        publish=lambda *_: None,
        llm=FakeProvider,
        embedder=lambda: None,
        record_usage=lambda _user, _ws, tokens: usage.append(tokens),
        chat=chat,
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[deps.get_ai_quota] = lambda: quota
    app.dependency_overrides[deps.get_chat_stream] = lambda: chat
    world.dispatcher.on_question = lambda message_id: ChatRun(message_id, ai_deps).run()
    return AiWorld(world, ai_deps, quota, usage)


def sse(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in body.strip().split("\n\n"):
        lines = block.split("\n")
        if lines[0].startswith(":"):
            continue
        events.append(
            (lines[0].removeprefix("event: "), json.loads(lines[1].removeprefix("data: ")))
        )
    return events


# ------------------------------------------------------------------------- AI off


async def test_app_works_with_ai_disabled(world: DocsWorld) -> None:
    owner = await world.user("ada")
    doc_id, _ = await world.upload(owner, world.pdf(2))
    status = await world.api.get(url("/ai/status"), headers=owner.headers)
    assert status.json()["enabled"] is False
    r = await world.api.post(url(f"/documents/{doc_id}/ai/summary"), json={}, headers=owner.headers)
    assert r.status_code == 503
    assert r.json()["code"] == "ai_disabled"
    r = await world.api.post(
        url(f"/documents/{doc_id}/ai/conversations"), json={}, headers=owner.headers
    )
    assert r.status_code == 503
    # Everything else is unaffected.
    assert (
        await world.api.get(url(f"/documents/{doc_id}"), headers=owner.headers)
    ).status_code == 200


# ------------------------------------------------------------------------- chat


async def test_chat_streams_answers_that_cite_the_right_pages(ai: AiWorld) -> None:
    api = ai.world.api
    owner = await ai.world.user("ada")
    doc_id = await ai.document(owner)
    conv = await api.post(
        url(f"/documents/{doc_id}/ai/conversations"), json={}, headers=owner.headers
    )
    assert conv.status_code == 201, conv.text
    conv_id = conv.json()["id"]

    r = await api.post(
        url(f"/ai/conversations/{conv_id}/messages"),
        json={"content": "What is the notice period?"},
        headers=owner.headers,
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/event-stream")
    events = sse(r.text)
    names = [e for e, _ in events]
    assert names[0] == "question"
    assert "delta" in names
    assert names[-1] == "done"
    answer = events[-1][1]["message"]
    assert [c["page"] for c in answer["citations"]] == [2]
    assert "notice period" in answer["citations"][0]["snippet"].lower()
    assert answer["citations"][0]["spans"]

    # A follow-up in the same conversation cites another page.
    r = await api.post(
        url(f"/ai/conversations/{conv_id}/messages"),
        json={"content": "Where do questions go?"},
        headers=owner.headers,
    )
    assert [c["page"] for c in sse(r.text)[-1][1]["message"]["citations"]] == [3]

    messages = (
        await api.get(url(f"/ai/conversations/{conv_id}/messages"), headers=owner.headers)
    ).json()
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[1]["citations"][0]["page"] == 2
    assert messages[1]["tokens_out"] > 0
    assert ai.usage and all(t > 0 for t in ai.usage)

    listed = await api.get(url(f"/documents/{doc_id}/ai/conversations"), headers=owner.headers)
    assert listed.json()[0]["title"] == "What is the notice period?"


async def test_chat_permissions_and_validation(ai: AiWorld) -> None:
    api = ai.world.api
    owner, other = await ai.world.user("ada"), await ai.world.user("bob")
    doc_id = await ai.document(owner)
    conv_id = (
        await api.post(url(f"/documents/{doc_id}/ai/conversations"), json={}, headers=owner.headers)
    ).json()["id"]

    # Someone else's chat, or a document without access, is invisible.
    for r in (
        await api.get(url(f"/ai/conversations/{conv_id}/messages"), headers=other.headers),
        await api.post(
            url(f"/ai/conversations/{conv_id}/messages"),
            json={"content": "hi"},
            headers=other.headers,
        ),
        await api.post(
            url(f"/documents/{doc_id}/ai/conversations"), json={}, headers=other.headers
        ),
        await api.post(
            url(f"/documents/{uuid.uuid4()}/ai/summary"), json={}, headers=owner.headers
        ),
    ):
        assert r.status_code == 404, r.text

    r = await api.post(
        url(f"/ai/conversations/{conv_id}/messages"), json={"content": "   "}, headers=owner.headers
    )
    assert r.status_code == 422

    assert (
        await api.delete(url(f"/ai/conversations/{conv_id}"), headers=owner.headers)
    ).status_code == 204
    gone = await api.get(url(f"/ai/conversations/{conv_id}/messages"), headers=owner.headers)
    assert gone.status_code == 404


# ------------------------------------------------------------------------- jobs


async def test_summary_is_cached_per_version(ai: AiWorld) -> None:
    api = ai.world.api
    owner, viewer = await ai.world.user("ada"), await ai.world.user("bob")
    doc_id = await ai.document(owner)
    await ai.world.share(doc_id, viewer, DocumentRole.VIEWER, owner)

    first = await api.post(url(f"/documents/{doc_id}/ai/summary"), json={}, headers=owner.headers)
    assert first.json()["cached"] is False
    job = await ai.finish(owner, first)
    assert job["result"]["kind"] == "summary"
    assert "Master Services Agreement" in job["result"]["summary"]
    assert job["result"]["truncated"] is False

    # Same version + prompt + length: reused, for any reader, at no cost.
    again = await api.post(url(f"/documents/{doc_id}/ai/summary"), json={}, headers=viewer.headers)
    assert again.json() == {"job_id": first.json()["job_id"], "cached": True}
    detailed = await api.post(
        url(f"/documents/{doc_id}/ai/summary"), json={"length": "detailed"}, headers=owner.headers
    )
    assert detailed.json()["cached"] is False

    bad = await api.post(
        url(f"/documents/{doc_id}/ai/summary"), json={"length": "huge"}, headers=owner.headers
    )
    assert bad.status_code == 422


async def test_extraction_returns_values_with_pages(ai: AiWorld) -> None:
    api = ai.world.api
    owner = await ai.world.user("ada")
    doc_id = await ai.document(owner)
    r = await api.post(
        url(f"/documents/{doc_id}/ai/extract"),
        json={"fields": [{"field": "Invoice total"}, {"field": "IBAN", "description": "Bank"}]},
        headers=owner.headers,
    )
    job = await ai.finish(owner, r)
    assert job["result"]["fields"] == [
        {"field": "Invoice total", "value": "1,200 EUR", "page": 3, "quote": "1,200 EUR"},
        {"field": "IBAN", "value": None, "page": None, "quote": None},
    ]
    bodies: list[dict[str, Any]] = [
        {"fields": []},
        {"fields": [{"field": "a"}, {"field": "A"}]},
        {"fields": [{"field": "<script>"}]},
    ]
    for body in bodies:
        bad = await api.post(
            url(f"/documents/{doc_id}/ai/extract"), json=body, headers=owner.headers
        )
        assert bad.status_code == 422, body


async def test_redaction_suggestions_are_located_for_review(ai: AiWorld) -> None:
    api = ai.world.api
    owner, viewer = await ai.world.user("ada"), await ai.world.user("bob")
    doc_id = await ai.document(owner)
    await ai.world.share(doc_id, viewer, DocumentRole.VIEWER, owner)

    denied = await api.post(
        url(f"/documents/{doc_id}/ai/redaction-suggestions"), headers=viewer.headers
    )
    assert denied.status_code == 403

    r = await api.post(url(f"/documents/{doc_id}/ai/redaction-suggestions"), headers=owner.headers)
    job = await ai.finish(owner, r)
    found = {(s["category"], s["text"]): s for s in job["result"]["suggestions"]}
    assert set(found) == {("email", "jane.doe@example.com"), ("phone", "+1 415 555 0100")}
    email = found[("email", "jane.doe@example.com")]
    assert email["page_index"] == 2
    [[x0, y0, x1, y1]] = email["rects"]
    assert 0 < x0 < x1 < 612
    assert 0 < y0 < y1 < 792
    assert y0 > 600  # near the top of the page, in PDF space (origin bottom-left)

    # Suggestions are never applied: no annotations were created.
    annotations = await api.get(url(f"/documents/{doc_id}/annotations"), headers=owner.headers)
    assert annotations.json()["items"] == []


async def test_quota_and_document_state_guards(ai: AiWorld) -> None:
    api = ai.world.api
    owner = await ai.world.user("ada")
    doc_id = await ai.document(owner)

    await ai.world.db.execute(
        text("UPDATE documents SET is_scanned = true WHERE id = :id"), {"id": doc_id}
    )
    await ai.world.db.commit()
    r = await api.post(url(f"/documents/{doc_id}/ai/summary"), json={}, headers=owner.headers)
    assert r.status_code == 409
    assert r.json()["code"] == "document_needs_ocr"
    await ai.world.db.execute(
        text("UPDATE documents SET is_scanned = false WHERE id = :id"), {"id": doc_id}
    )
    await ai.world.db.commit()

    await ai.quota.record(uuid.UUID(owner.id), uuid.UUID(owner.workspace_id), 10_000)
    r = await api.post(url(f"/documents/{doc_id}/ai/summary"), json={}, headers=owner.headers)
    assert r.status_code == 429
    assert r.json()["code"] == "ai_quota_exceeded"
    status = (await api.get(url("/ai/status"), headers=owner.headers)).json()
    assert status["enabled"] is True
    assert status["tokens_used"] == 10_000
