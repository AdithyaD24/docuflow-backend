"""Phase 6 end-to-end on real Postgres + MinIO: page operations make new versions and carry
annotations along; merge/split/extract make new documents; idempotency keys; export with
annotations opens as a normal PDF with native annotation objects."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pymupdf
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ProcessingJob
from app.models.enums import DocumentRole, JobType
from app.worker.pipelines.pdf_ops import PdfOpRun
from app.worker.tasks.ingest import default_deps
from tests.integration.world import Actor, DocsWorld

pytestmark = pytest.mark.integration


def highlight(page: int, y: float = 700) -> dict[str, Any]:
    return {
        "page_index": page,
        "type": "highlight",
        "geometry": {"rects": [[72, y, 300, y + 12]]},
        "style": {"color": "#ffd400", "opacity": 0.4},
    }


async def annotate(world: DocsWorld, who: Actor, doc_id: str, body: dict[str, Any]) -> str:
    r = await world.api.post(
        f"/api/v1/documents/{doc_id}/annotations", json=body, headers=who.headers
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def post(
    world: DocsWorld, who: Actor, path: str, body: Any = None, key: str | None = None
) -> httpx.Response:
    headers = who.headers | ({"Idempotency-Key": key} if key else {})
    return await world.api.post(f"/api/v1{path}", json=body, headers=headers)


async def run(world: DocsWorld, who: Actor, r: httpx.Response) -> dict[str, Any]:
    """Run the accepted job's worker inline and return the job."""
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    PdfOpRun(uuid.UUID(job_id), default_deps()).run()
    job: dict[str, Any] = (
        await world.api.get(f"/api/v1/jobs/{job_id}", headers=who.headers)
    ).json()
    return job


async def detail(world: DocsWorld, who: Actor, doc_id: str) -> dict[str, Any]:
    r = await world.api.get(f"/api/v1/documents/{doc_id}", headers=who.headers)
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


# ------------------------------------------------------------------ new versions


async def test_organize_moves_annotations_and_restore(world: DocsWorld) -> None:
    ada = await world.user("ada")
    doc_id, _ = await world.upload(ada, world.pdf(pages=4))
    on_first = await annotate(world, ada, doc_id, highlight(0))
    on_second = await annotate(world, ada, doc_id, highlight(1))
    on_last = await annotate(world, ada, doc_id, highlight(3))
    thread = await world.api.post(
        f"/api/v1/documents/{doc_id}/threads",
        json={"annotation_id": on_last, "body": "check the total"},
        headers=ada.headers,
    )
    assert thread.status_code == 201, thread.text

    # Keep pages 4 (rotated) and 1; pages 2 and 3 go. One job, one new version.
    organize = [{"page": 4, "rotate": 90}, {"page": 1}]
    job = await run(
        world,
        ada,
        await post(world, ada, f"/documents/{doc_id}/pages/organize", {"pages": organize}),
    )
    assert job["status"] == "succeeded", job
    assert job["job_type"] == "organize"
    assert job["result"]["version_number"] == 2
    assert (job["result"]["annotations_moved"], job["result"]["annotations_removed"]) == (2, 1)

    doc = await detail(world, ada, doc_id)
    assert doc["page_count"] == 2
    assert doc["current_version"]["version_number"] == 2
    assert [p["rotation"] for p in doc["pages"]] == [90, 0]
    listing = await world.api.get(f"/api/v1/documents/{doc_id}/annotations", headers=ada.headers)
    pages = {a["id"]: a["page_index"] for a in listing.json()["items"]}
    assert pages == {on_last: 0, on_first: 1}
    assert on_second not in pages
    threads = await world.api.get(f"/api/v1/documents/{doc_id}/threads", headers=ada.headers)
    assert [t["page_index"] for t in threads.json()] == [0]

    # New annotations land on the new version; old ones are no longer addressable by page 3.
    bad = await world.api.post(
        f"/api/v1/documents/{doc_id}/annotations", json=highlight(3), headers=ada.headers
    )
    assert bad.status_code == 422

    versions = await world.api.get(f"/api/v1/documents/{doc_id}/versions", headers=ada.headers)
    assert [v["version_number"] for v in versions.json()] == [2, 1] or [
        v["version_number"] for v in versions.json()
    ] == [1, 2]

    # Restore version 1 as version 3: four pages again, annotations stay on their index.
    restored = await run(
        world, ada, await post(world, ada, f"/documents/{doc_id}/versions/1/restore")
    )
    assert restored["status"] == "succeeded", restored
    doc = await detail(world, ada, doc_id)
    assert (doc["page_count"], doc["current_version"]["version_number"]) == (4, 3)
    assert doc["current_version"]["change_summary"] == "Restored version 1"
    already = await post(world, ada, f"/documents/{doc_id}/versions/3/restore")
    assert already.status_code == 409
    missing = await post(world, ada, f"/documents/{doc_id}/versions/9/restore")
    assert missing.status_code == 404


async def test_rotate_reorder_delete_insert_compress(world: DocsWorld) -> None:
    ada = await world.user("ada")
    doc_id, _ = await world.upload(ada, world.pdf(pages=3))
    other_id, _ = await world.upload(ada, world.pdf(pages=2), name="appendix.pdf")
    base = f"/documents/{doc_id}"

    job = await run(
        world, ada, await post(world, ada, f"{base}/pages/rotate", {"pages": [2], "degrees": 90})
    )
    assert job["job_type"] == "rotate" and job["status"] == "succeeded", job
    assert [p["rotation"] for p in (await detail(world, ada, doc_id))["pages"]] == [0, 90, 0]

    job = await run(
        world, ada, await post(world, ada, f"{base}/pages/reorder", {"order": [3, 1, 2]})
    )
    assert job["status"] == "succeeded", job
    assert [p["rotation"] for p in (await detail(world, ada, doc_id))["pages"]] == [0, 0, 90]

    job = await run(world, ada, await post(world, ada, f"{base}/pages/delete", {"pages": [1]}))
    assert job["status"] == "succeeded", job
    assert (await detail(world, ada, doc_id))["page_count"] == 2

    insert = {"source_document_id": other_id, "after_page": 1, "source_pages": "2"}
    job = await run(world, ada, await post(world, ada, f"{base}/pages/insert", insert))
    assert job["status"] == "succeeded", job
    assert (await detail(world, ada, doc_id))["page_count"] == 3

    job = await run(world, ada, await post(world, ada, f"{base}/compress"))
    assert job["status"] == "succeeded", job
    doc = await detail(world, ada, doc_id)
    assert (doc["page_count"], doc["current_version"]["version_number"]) == (3, 6)


async def test_validation_permissions_and_conflicts(world: DocsWorld) -> None:
    ada, bo, zed = await world.user("ada"), await world.user("bo"), await world.user("zed")
    doc_id, _ = await world.upload(ada, world.pdf(pages=3))
    await world.share(doc_id, bo, DocumentRole.VIEWER, ada)
    base = f"/documents/{doc_id}"

    assert (await post(world, bo, f"{base}/pages/delete", {"pages": [1]})).status_code == 403
    assert (await post(world, zed, f"{base}/pages/delete", {"pages": [1]})).status_code == 404
    assert (await post(world, ada, f"{base}/pages/delete", {"pages": [9]})).status_code == 422
    everything = await post(world, ada, f"{base}/pages/delete", {"pages": [1, 2, 3]})
    assert everything.status_code == 422
    assert everything.json()["code"] == "no_pages_left"
    assert (
        await post(world, ada, f"{base}/pages/reorder", {"order": [1, 1, 2]})
    ).status_code == 422
    rot = await post(world, ada, f"{base}/pages/rotate", {"pages": [1], "degrees": 45})
    assert rot.status_code == 422
    same = await post(
        world, ada, f"{base}/pages/organize", {"pages": [{"page": n} for n in (1, 2, 3)]}
    )
    assert same.json()["code"] == "no_change"
    split = await post(world, ada, f"{base}/split", {})
    assert split.status_code == 422

    # One version-changing job at a time per document.
    first = await post(world, ada, f"{base}/pages/delete", {"pages": [1]})
    assert first.status_code == 202
    second = await post(world, ada, f"{base}/pages/delete", {"pages": [2]})
    assert second.status_code == 409
    assert second.json()["code"] == "operation_in_progress"
    # A viewer can still export (download), but not someone without access.
    assert (await post(world, bo, f"{base}/export", {"flatten": False})).status_code == 202
    assert (await post(world, zed, f"{base}/export", {"flatten": False})).status_code == 404


# ------------------------------------------------------------------ new documents


async def test_merge_is_idempotent(world: DocsWorld, db: AsyncSession) -> None:
    ada = await world.user("ada")
    a_id, _ = await world.upload(ada, world.pdf(pages=2), name="a.pdf")
    b_id, _ = await world.upload(ada, world.pdf(pages=3), name="b.pdf")
    body = {"document_ids": [a_id, b_id], "name": "Combined", "page_ranges": [None, "2-3"]}

    first = await post(world, ada, "/documents/merge", body, key="merge-key-1")
    again = await post(world, ada, "/documents/merge", body, key="merge-key-1")
    assert first.status_code == again.status_code == 202
    assert first.json()["job_id"] == again.json()["job_id"]
    count = await db.scalar(
        select(func.count())
        .select_from(ProcessingJob)
        .where(ProcessingJob.job_type == JobType.MERGE)
    )
    assert count == 1
    assert world.dispatcher.enqueued.count(uuid.UUID(first.json()["job_id"])) == 1

    other = await post(world, ada, "/documents/merge", body | {"name": "Else"}, key="merge-key-1")
    assert other.status_code == 409
    assert other.json()["code"] == "idempotency_key_reused"

    job = await run(world, ada, first)
    assert job["status"] == "succeeded", job
    [made] = job["result"]["documents"]
    assert made["name"] == "Combined.pdf" and made["page_count"] == 4
    doc = await detail(world, ada, made["document_id"])
    assert doc["status"] == "ready" and doc["my_permission"] == "owner"
    assert doc["current_version"]["version_number"] == 1

    # A retried worker run is a no-op: still one document.
    PdfOpRun(uuid.UUID(first.json()["job_id"]), default_deps()).run()
    listing = await world.api.get(
        "/api/v1/documents", params={"workspace_id": ada.workspace_id}, headers=ada.headers
    )
    assert sorted(d["name"] for d in listing.json()["items"]) == ["Combined.pdf", "a.pdf", "b.pdf"]


async def test_split_and_extract(world: DocsWorld) -> None:
    ada = await world.user("ada")
    doc_id, _ = await world.upload(ada, world.pdf(pages=5), name="report.pdf")

    job = await run(
        world, ada, await post(world, ada, f"/documents/{doc_id}/split", {"every_n": 2})
    )
    assert job["status"] == "succeeded", job
    parts = job["result"]["documents"]
    assert [(p["name"], p["page_count"]) for p in parts] == [
        ("report (part 1).pdf", 2),
        ("report (part 2).pdf", 2),
        ("report (part 3).pdf", 1),
    ]

    job = await run(
        world,
        ada,
        await post(
            world, ada, f"/documents/{doc_id}/pages/extract", {"pages": [5, 1], "name": "x"}
        ),
    )
    assert job["status"] == "succeeded", job
    assert job["result"]["documents"][0]["page_count"] == 2
    # The source document is untouched.
    assert (await detail(world, ada, doc_id))["current_version"]["version_number"] == 1


# ------------------------------------------------------------------ export


async def test_export_with_annotations(world: DocsWorld) -> None:
    ada = await world.user("ada")
    doc_id, _ = await world.upload(ada, world.pdf(pages=2))
    hl = await annotate(world, ada, doc_id, highlight(0))
    await annotate(
        world,
        ada,
        doc_id,
        {"page_index": 1, "type": "ink", "geometry": {"paths": [[[100, 100], [150, 160]]]}},
    )
    await world.api.post(
        f"/api/v1/documents/{doc_id}/threads",
        json={"annotation_id": hl, "body": "Please confirm"},
        headers=ada.headers,
    )

    job = await run(world, ada, await post(world, ada, f"/documents/{doc_id}/export", {}))
    assert job["status"] == "succeeded", job
    assert job["result"]["annotations"] == 2
    assert "export_key" not in job["result"]
    link = await world.api.get(f"/api/v1/jobs/{job['id']}/download", headers=ada.headers)
    assert link.status_code == 200, link.text
    assert link.json()["file_name"].endswith("(annotated).pdf")
    async with httpx.AsyncClient() as raw:
        data = (await raw.get(link.json()["url"])).content
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        first = pdf[0]
        annots = [(a.type[1], dict(a.info)) for a in first.annots()]
        assert annots[0][0] == "Highlight"
        assert annots[0][1]["title"] == "ada"
        assert "ada: Please confirm" in annots[0][1]["content"]
        second = pdf[1]
        assert [a.type[1] for a in second.annots()] == ["Ink"]

    # download?flatten=true is the same export as a job, burned in.
    flat = await world.api.get(
        f"/api/v1/documents/{doc_id}/download", params={"flatten": "true"}, headers=ada.headers
    )
    job = await run(world, ada, flat)
    assert job["status"] == "succeeded" and job["result"]["flatten"] is True, job
    link = await world.api.get(f"/api/v1/jobs/{job['id']}/download", headers=ada.headers)
    async with httpx.AsyncClient() as raw:
        data = (await raw.get(link.json()["url"])).content
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        page = pdf[0]
        assert list(page.annots()) == []

    # Exports are personal, and not ready until they finish.
    bo = await world.user("bo")
    assert (
        await world.api.get(f"/api/v1/jobs/{job['id']}/download", headers=bo.headers)
    ).status_code == 404
    pending = await post(world, ada, f"/documents/{doc_id}/export", {"flatten": True, "version": 1})
    not_yet = await world.api.get(
        f"/api/v1/jobs/{pending.json()['job_id']}/download", headers=ada.headers
    )
    assert not_yet.status_code == 409
