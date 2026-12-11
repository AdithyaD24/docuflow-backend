"""Phase 2 end-to-end on real Postgres + MinIO (+ ClamAV when reachable): upload straight to
object storage, complete, ingest, view, download, list, permissions, folders, jobs, trash."""

from __future__ import annotations

import socket
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.core.config import Settings, get_settings
from app.db.uuid7 import uuid7
from app.models import ActivityLog, Document, DocumentPermission, Notification
from app.models.enums import DocumentRole
from app.storage.bootstrap import ensure_bucket
from app.worker import maintenance
from app.worker.pipelines.ingest import IngestRun
from app.worker.tasks.ingest import default_deps
from tests import pdf_factory as f
from tests.conftest import PASSWORD
from tests.fakes import FakeMailer

pytestmark = pytest.mark.integration

EICAR = rb"X5O!P%@AP[4\PZX54(P^)7CC)7}$" + rb"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
MB = 1024 * 1024


def clamd_reachable(settings: Settings) -> bool:
    try:
        with socket.create_connection((settings.clamav_host, settings.clamav_port), timeout=2):
            return True
    except OSError:
        return False


@dataclass
class RecordingDispatcher:
    enqueued: list[uuid.UUID] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)

    def enqueue_ingest(self, job_id: uuid.UUID) -> str:
        self.enqueued.append(job_id)
        return f"task-{job_id}"

    def revoke(self, celery_task_id: str) -> None:
        self.revoked.append(celery_task_id)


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

    def pdf(self, pages: int = 3) -> bytes:
        return f.text_pdf(self.tmp / f"{uuid.uuid4()}.pdf", pages=pages).read_bytes()


@pytest.fixture(scope="session")
def bucket() -> None:
    ensure_bucket(attempts=5)


@pytest.fixture
async def world(
    sql_api: tuple[httpx.AsyncClient, FakeMailer], app: FastAPI, bucket: None, tmp_path: Path
) -> DocsWorld:
    dispatcher = RecordingDispatcher()
    app.dependency_overrides[deps.get_dispatcher] = lambda: dispatcher
    return DocsWorld(sql_api[0], dispatcher, tmp_path)


# ------------------------------------------------------------------ upload → view → download


async def test_upload_ingest_view_download(world: DocsWorld, db: AsyncSession) -> None:
    ada = await world.user("ada")
    doc_id, job_id = await world.upload(ada, world.pdf(pages=3))
    api = world.api

    job = (await api.get(f"/api/v1/jobs/{job_id}", headers=ada.headers)).json()
    assert job["status"] == "succeeded", job
    assert job["progress"] == 100

    r = await api.get(f"/api/v1/documents/{doc_id}", headers=ada.headers)
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["status"] == "ready"
    assert detail["page_count"] == 3
    assert detail["my_permission"] == "owner"
    assert detail["current_version"]["version_number"] == 1
    assert len(detail["pages"]) == 3
    assert r.headers["etag"]
    async with httpx.AsyncClient() as raw:
        thumb = await raw.get(detail["pages"][0]["thumbnail_url"])
        assert thumb.status_code == 200
        assert thumb.content.startswith(b"\x89PNG")

        redirect = await api.get(
            f"/api/v1/documents/{doc_id}/pages/1/thumbnail", headers=ada.headers
        )
        assert redirect.status_code == 307
        assert (
            await api.get(f"/api/v1/documents/{doc_id}/pages/9/thumbnail", headers=ada.headers)
        ).status_code == 404

        dl = await api.get(f"/api/v1/documents/{doc_id}/download", headers=ada.headers)
        assert dl.status_code == 200, dl.text
        assert dl.json()["file_name"] == "contract.pdf"
        pdf = await raw.get(dl.json()["url"])
        assert pdf.status_code == 200
        assert pdf.content.startswith(b"%PDF")
        assert b"/ObjStm" in pdf.content  # packed for the viewer (D-039)
        assert "attachment" in pdf.headers["content-disposition"]

        view = await api.get(f"/api/v1/documents/{doc_id}/view", headers=ada.headers)
        assert view.status_code == 200, view.text
        assert view.json()["version_number"] == 1
        assert view.json()["size_bytes"] == len(pdf.content)
        ranged = await raw.get(view.json()["url"], headers={"Range": "bytes=0-1023"})
        assert ranged.status_code == 206
        assert ranged.content.startswith(b"%PDF")
        assert len(ranged.content) == 1024
        assert "attachment" not in ranged.headers.get("content-disposition", "")

    versions = (await api.get(f"/api/v1/documents/{doc_id}/versions", headers=ada.headers)).json()
    assert [v["version_number"] for v in versions] == [1]
    actions = set(
        (
            await db.scalars(
                select(ActivityLog.action).where(ActivityLog.document_id == uuid.UUID(doc_id))
            )
        ).all()
    )
    assert {"document.uploaded", "document.downloaded"} <= actions
    flat = await api.get(f"/api/v1/documents/{doc_id}/download?flatten=true", headers=ada.headers)
    assert flat.status_code == 501


async def test_complete_is_idempotent(world: DocsWorld) -> None:
    ada = await world.user("ada")
    data = world.pdf()
    plan = await world.start_upload(ada, data)
    async with httpx.AsyncClient() as raw:
        await raw.put(str(plan["url"]), content=data, headers={"Content-Type": "application/pdf"})
    url = f"/api/v1/documents/uploads/{plan['document_id']}/complete"
    key = {"Idempotency-Key": "merge-123"}
    first = await world.api.post(url, headers=ada.headers | key)
    second = await world.api.post(url, headers=ada.headers | key)
    third = await world.api.post(url, headers=ada.headers)
    assert first.status_code == second.status_code == third.status_code == 202
    assert first.json() == second.json() == third.json()
    assert len(world.dispatcher.enqueued) == 1


async def test_complete_before_bytes_arrive(world: DocsWorld) -> None:
    ada = await world.user("ada")
    plan = await world.start_upload(ada, b"x" * 100)
    r = await world.api.post(
        f"/api/v1/documents/uploads/{plan['document_id']}/complete", headers=ada.headers
    )
    assert r.status_code == 409
    assert r.json()["code"] == "upload_incomplete"


async def test_size_mismatch_is_rejected(world: DocsWorld) -> None:
    ada = await world.user("ada")
    plan = await world.start_upload(ada, b"x" * 100)
    async with httpx.AsyncClient() as raw:
        await raw.put(
            str(plan["url"]), content=b"y" * 50, headers={"Content-Type": "application/pdf"}
        )
    r = await world.api.post(
        f"/api/v1/documents/uploads/{plan['document_id']}/complete", headers=ada.headers
    )
    assert r.status_code == 400
    assert r.json()["code"] == "size_mismatch"


async def test_upload_validation(world: DocsWorld, settings: Settings) -> None:
    ada = await world.user("ada")
    base = {"workspace_id": ada.workspace_id, "name": "a.pdf"}
    too_big = await world.api.post(
        "/api/v1/documents/uploads",
        json=base | {"size_bytes": settings.upload_max_bytes + 1},
        headers=ada.headers,
    )
    assert too_big.status_code == 413
    wrong_type = await world.api.post(
        "/api/v1/documents/uploads",
        json=base | {"size_bytes": 10, "content_type": "image/png"},
        headers=ada.headers,
    )
    assert wrong_type.status_code == 415
    bad = await world.api.post(
        "/api/v1/documents/uploads", json=base | {"size_bytes": -1}, headers=ada.headers
    )
    assert bad.status_code == 422
    assert (
        await world.api.get("/api/v1/documents/not-a-uuid/view", headers=ada.headers)
    ).status_code == 422
    assert (await world.api.get(f"/api/v1/documents/{uuid7()}/view")).status_code == 401


async def test_multipart_upload(world: DocsWorld, app: FastAPI, settings: Settings) -> None:
    app.dependency_overrides[get_settings] = lambda: settings.model_copy(
        update={"multipart_threshold_bytes": 1, "multipart_part_size_bytes": 5 * MB}
    )
    ada = await world.user("ada")
    data = world.pdf() + b"\n%" + b"p" * (6 * MB)  # padding after %%EOF is a PDF comment
    plan = await world.start_upload(ada, data)
    assert plan["method"] == "MULTIPART"
    parts_in = plan["parts"]
    assert isinstance(parts_in, list)
    assert len(parts_in) == 2
    part_size = int(str(plan["part_size"]))
    etags = []
    async with httpx.AsyncClient(timeout=60) as raw:
        for p in parts_in:
            n = p["part_number"]
            chunk = data[(n - 1) * part_size : n * part_size]
            put = await raw.put(p["url"], content=chunk)
            assert put.status_code == 200, put.text
            etags.append({"part_number": n, "etag": put.headers["etag"]})
    done = await world.api.post(
        f"/api/v1/documents/uploads/{plan['document_id']}/complete",
        json={"upload_id": plan["upload_id"], "parts": etags},
        headers=ada.headers,
    )
    assert done.status_code == 202, done.text
    IngestRun(uuid.UUID(done.json()["job_id"]), default_deps()).run()
    doc = (
        await world.api.get(f"/api/v1/documents/{plan['document_id']}", headers=ada.headers)
    ).json()
    assert doc["status"] == "ready"


async def test_eicar_is_quarantined(world: DocsWorld, db: AsyncSession, settings: Settings) -> None:
    """Phase 2 acceptance: an infected upload is quarantined (needs a running clamd)."""
    if not settings.clamav_enabled or not clamd_reachable(settings):
        pytest.skip("clamd not reachable")
    ada = await world.user("ada")
    doc_id, job_id = await world.upload(ada, EICAR, name="eicar.pdf")
    doc = (await world.api.get(f"/api/v1/documents/{doc_id}", headers=ada.headers)).json()
    assert doc["status"] == "quarantined"
    job = (await world.api.get(f"/api/v1/jobs/{job_id}", headers=ada.headers)).json()
    assert job["status"] == "failed"
    assert job["result"]["code"] == "malware_detected"
    dl = await world.api.get(f"/api/v1/documents/{doc_id}/download", headers=ada.headers)
    assert dl.status_code == 409
    view = await world.api.get(f"/api/v1/documents/{doc_id}/view", headers=ada.headers)
    assert view.status_code == 409
    notes = (await db.scalars(select(Notification.type))).all()
    assert "document.quarantined" in notes


# ------------------------------------------------------------------ permissions


async def test_permissions(world: DocsWorld, db: AsyncSession) -> None:
    owner, viewer, outsider = (
        await world.user("owner"),
        await world.user("viewer"),
        await world.user("outsider"),
    )
    api = world.api
    await api.post(
        f"/api/v1/workspaces/{owner.workspace_id}/members",
        json={"email": "viewer@example.com", "role": "viewer"},
        headers=owner.headers,
    )
    doc_id, _ = await world.upload(owner, world.pdf(pages=1))

    # Workspace viewer: can see, can't change, can't upload.
    r = await api.get(f"/api/v1/documents/{doc_id}", headers=viewer.headers)
    assert r.status_code == 200
    assert r.json()["my_permission"] == "viewer"
    assert (
        await api.get(f"/api/v1/documents/{doc_id}/view", headers=viewer.headers)
    ).status_code == 200
    assert (
        await api.delete(f"/api/v1/documents/{doc_id}", headers=viewer.headers)
    ).status_code == 403
    up = await api.post(
        "/api/v1/documents/uploads",
        json={"workspace_id": owner.workspace_id, "name": "x.pdf", "size_bytes": 10},
        headers=viewer.headers,
    )
    assert up.status_code == 403

    # Outsider: nothing is revealed.
    assert (
        await api.get(f"/api/v1/documents/{doc_id}", headers=outsider.headers)
    ).status_code == 404
    assert (
        await api.get(f"/api/v1/documents/{doc_id}/view", headers=outsider.headers)
    ).status_code == 404
    listing = await api.get("/api/v1/documents", headers=outsider.headers)
    assert doc_id not in {d["id"] for d in listing.json()["items"]}
    up = await api.post(
        "/api/v1/documents/uploads",
        json={"workspace_id": owner.workspace_id, "name": "x.pdf", "size_bytes": 10},
        headers=outsider.headers,
    )
    assert up.status_code == 404

    # An explicit share makes it visible (SQL-side filtering includes shared documents).
    db.add(
        DocumentPermission(
            id=uuid7(),
            document_id=uuid.UUID(doc_id),
            user_id=uuid.UUID(outsider.id),
            permission=DocumentRole.COMMENTER,
            granted_by=uuid.UUID(owner.id),
        )
    )
    await db.commit()
    r = await api.get(f"/api/v1/documents/{doc_id}", headers=outsider.headers)
    assert r.json()["my_permission"] == "commenter"
    listing = await api.get("/api/v1/documents", headers=outsider.headers)
    assert doc_id in {d["id"] for d in listing.json()["items"]}


# ------------------------------------------------------------------ rename / move / trash


async def test_rename_move_with_if_match(world: DocsWorld) -> None:
    ada, bob = await world.user("ada"), await world.user("bob")
    api = world.api
    doc_id, _ = await world.upload(ada, world.pdf(pages=1))
    url = f"/api/v1/documents/{doc_id}"
    etag = (await api.get(url, headers=ada.headers)).headers["etag"]

    assert (await api.patch(url, json={"name": "New"}, headers=ada.headers)).status_code == 428
    stale = await api.patch(url, json={"name": "New"}, headers=ada.headers | {"If-Match": '"999"'})
    assert stale.status_code == 412
    ok = await api.patch(url, json={"name": "New"}, headers=ada.headers | {"If-Match": etag})
    assert ok.status_code == 200, ok.text
    assert ok.json()["name"] == "New"
    new_etag = ok.headers["etag"]
    assert new_etag != etag
    # The old ETag is now stale.
    again = await api.patch(url, json={"name": "X"}, headers=ada.headers | {"If-Match": etag})
    assert again.status_code == 412

    folder = await api.post(
        "/api/v1/folders",
        json={"workspace_id": ada.workspace_id, "name": "Contracts"},
        headers=ada.headers,
    )
    moved = await api.patch(
        url, json={"folder_id": folder.json()["id"]}, headers=ada.headers | {"If-Match": new_etag}
    )
    assert moved.json()["folder_id"] == folder.json()["id"]
    to_root = await api.patch(
        url, json={"folder_id": None}, headers=ada.headers | {"If-Match": moved.headers["etag"]}
    )
    assert to_root.json()["folder_id"] is None

    # A folder from another workspace is "not found".
    bobs = await api.post(
        "/api/v1/folders", json={"workspace_id": bob.workspace_id, "name": "B"}, headers=bob.headers
    )
    cross = await api.patch(
        url,
        json={"folder_id": bobs.json()["id"]},
        headers=ada.headers | {"If-Match": to_root.headers["etag"]},
    )
    assert cross.status_code == 404
    assert (await api.patch(url, json={"name": "a/b"}, headers=ada.headers)).status_code == 422


async def test_trash_restore_list_filters_and_pagination(world: DocsWorld) -> None:
    ada = await world.user("ada")
    api = world.api
    ids = []
    for name in ["delta.pdf", "alpha.pdf", "charlie.pdf", "bravo.pdf", "echo.pdf"]:
        plan = await world.start_upload(ada, b"x" * 10, name=name)  # uploading docs list too
        ids.append(str(plan["document_id"]))

    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, str | int] = {"limit": 2, "sort": "name"}
        if cursor:
            params["cursor"] = cursor
        page = (await api.get("/api/v1/documents", params=params, headers=ada.headers)).json()
        seen += [d["name"] for d in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == ["alpha.pdf", "bravo.pdf", "charlie.pdf", "delta.pdf", "echo.pdf"]

    newest_first = (
        await api.get("/api/v1/documents", params={"limit": 50}, headers=ada.headers)
    ).json()["items"]
    assert [d["id"] for d in newest_first] == list(reversed(ids))

    q = (await api.get("/api/v1/documents", params={"q": "CHAR"}, headers=ada.headers)).json()
    assert [d["name"] for d in q["items"]] == ["charlie.pdf"]
    literal = (await api.get("/api/v1/documents", params={"q": "%"}, headers=ada.headers)).json()
    assert literal["items"] == []  # LIKE wildcards are escaped

    assert (await api.delete(f"/api/v1/documents/{ids[0]}", headers=ada.headers)).status_code == 204
    live = (await api.get("/api/v1/documents", headers=ada.headers)).json()["items"]
    assert ids[0] not in {d["id"] for d in live}
    trash = (
        await api.get("/api/v1/documents", params={"trashed": True}, headers=ada.headers)
    ).json()["items"]
    assert [d["id"] for d in trash] == [ids[0]]
    assert (await api.get(f"/api/v1/documents/{ids[0]}", headers=ada.headers)).status_code == 404
    restored = await api.post(f"/api/v1/documents/{ids[0]}/restore", headers=ada.headers)
    assert restored.status_code == 200
    assert restored.json()["deleted_at"] is None
    bad = await api.get("/api/v1/documents", params={"cursor": "zzz"}, headers=ada.headers)
    assert bad.status_code == 400


# ------------------------------------------------------------------ folders


async def test_folder_tree(world: DocsWorld) -> None:
    ada = await world.user("ada")
    api, h = world.api, ada.headers

    async def mk(name: str, parent: str | None = None) -> httpx.Response:
        return await api.post(
            "/api/v1/folders",
            json={"workspace_id": ada.workspace_id, "name": name, "parent_id": parent},
            headers=h,
        )

    a = (await mk("A")).json()
    b = (await mk("B", a["id"])).json()
    assert (await mk("A")).status_code == 409
    assert (await mk("A", a["id"])).status_code == 201  # same name, different parent is fine

    roots = (
        await api.get("/api/v1/folders", params={"workspace_id": ada.workspace_id}, headers=h)
    ).json()
    assert [r["name"] for r in roots] == ["A"]

    cycle = await api.patch(f"/api/v1/folders/{a['id']}", json={"parent_id": b["id"]}, headers=h)
    assert cycle.status_code == 400
    assert cycle.json()["code"] == "folder_cycle"
    assert (await api.delete(f"/api/v1/folders/{a['id']}", headers=h)).status_code == 409
    assert (await api.delete(f"/api/v1/folders/{b['id']}", headers=h)).status_code == 204
    assert (await mk("B", a["id"])).status_code == 201  # trashed name can be reused


# ------------------------------------------------------------------ jobs


async def test_job_visibility_and_cancel(world: DocsWorld) -> None:
    ada, eve = await world.user("ada"), await world.user("eve")
    _, job_id = await world.upload(ada, world.pdf(pages=1), ingest=False)
    url = f"/api/v1/jobs/{job_id}"
    assert (await world.api.get(url, headers=eve.headers)).status_code == 404
    assert (await world.api.post(f"{url}/cancel", headers=eve.headers)).status_code == 404
    r = await world.api.post(f"{url}/cancel", headers=ada.headers)
    assert r.status_code == 200
    assert r.json()["status"] == "cancelled"
    assert world.dispatcher.revoked == [f"task-{job_id}"]
    assert (await world.api.post(f"{url}/cancel", headers=ada.headers)).status_code == 409
    IngestRun(uuid.UUID(job_id), default_deps()).run()  # worker picks it up late: no-op
    assert (await world.api.get(url, headers=ada.headers)).json()["status"] == "cancelled"


# ------------------------------------------------------------------ maintenance


async def test_maintenance(world: DocsWorld, db: AsyncSession, settings: Settings) -> None:
    ada = await world.user("ada")
    doc_id, _ = await world.upload(ada, world.pdf(pages=1))
    await world.api.delete(f"/api/v1/documents/{doc_id}", headers=ada.headers)
    orphan = await world.start_upload(ada, b"x" * 10, name="never-finished.pdf")

    future = datetime.now(UTC) + timedelta(days=settings.trash_retention_days + 1)
    assert maintenance.purge_trash(settings, now=future) == 1
    assert maintenance.clean_orphan_uploads(settings, now=future) == 1
    db.expire_all()
    remaining = (await db.scalars(select(Document.id))).all()
    assert uuid.UUID(doc_id) not in remaining
    assert uuid.UUID(str(orphan["document_id"])) not in remaining
