"""Phase 8 end to end on real Postgres + object storage: form fields and values (persist and
appear in the export), saved and placed signatures, OCR making a scan searchable, and global
search with page snippets filtered by permission."""

from __future__ import annotations

import shutil
import uuid
from typing import Any

import httpx
import pymupdf
import pytest

from app.worker.pipelines.pdf_ops import PdfOpRun
from app.worker.tasks.ingest import default_deps
from tests import pdf_factory as f
from tests.integration.world import Actor, DocsWorld

pytestmark = pytest.mark.integration


def url(path: str) -> str:
    return f"/api/v1{path}"


async def run_job(world: DocsWorld, who: Actor, r: httpx.Response) -> dict[str, Any]:
    assert r.status_code == 202, r.text
    return await finish(world, who, r.json()["job_id"])


async def finish(world: DocsWorld, who: Actor, job_id: str) -> dict[str, Any]:
    PdfOpRun(uuid.UUID(job_id), default_deps()).run()
    job: dict[str, Any] = (await world.api.get(url(f"/jobs/{job_id}"), headers=who.headers)).json()
    return job


async def exported(world: DocsWorld, who: Actor, doc_id: str, *, flatten: bool) -> bytes:
    job = await run_job(
        world,
        who,
        await world.api.post(
            url(f"/documents/{doc_id}/export"), json={"flatten": flatten}, headers=who.headers
        ),
    )
    assert job["status"] == "succeeded", job
    link = (await world.api.get(url(f"/jobs/{job['id']}/download"), headers=who.headers)).json()
    async with httpx.AsyncClient() as raw:
        r = await raw.get(link["url"])
        assert r.status_code == 200
        return r.content


def widget_values(data: bytes) -> dict[str, Any]:
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        page = doc[0]
        return {w.field_name: w.field_value for w in page.widgets()}


# ------------------------------------------------------------------ forms


async def test_form_values_persist_and_appear_in_export(world: DocsWorld) -> None:
    ada, bo = await world.user("ada"), await world.user("bo")
    data = f.form_pdf(world.tmp / "form.pdf").read_bytes()
    doc_id, _ = await world.upload(ada, data, name="application.pdf")
    api = world.api

    form = (await api.get(url(f"/documents/{doc_id}/form"), headers=ada.headers)).json()
    fields = {x["name"]: x for x in form["fields"]}
    assert set(fields) == {"full_name", "notes", "agree", "country", "reference"}
    assert fields["full_name"]["rect"] == [72.0, 692.0, 300.0, 712.0]
    assert fields["country"]["options"] == ["India", "France", "Peru"]
    assert fields["reference"]["read_only"] is True
    assert form["values"] == {}

    # 404 without access, 403 for a viewer, 422 for values that don't fit.
    missing = await api.get(url(f"/documents/{doc_id}/form"), headers=bo.headers)
    assert missing.status_code == 404
    await world.api.post(
        url(f"/documents/{doc_id}/permissions"),
        json={"email": "bo@example.com", "role": "viewer"},
        headers=ada.headers,
    )
    assert (await api.get(url(f"/documents/{doc_id}/form"), headers=bo.headers)).status_code == 200
    denied = await api.put(
        url(f"/documents/{doc_id}/form"),
        json={"values": {"full_name": "Bo"}},
        headers=bo.headers,
    )
    assert denied.status_code == 403
    bad = await api.put(
        url(f"/documents/{doc_id}/form"),
        json={"values": {"country": "Atlantis", "reference": "x", "nope": 1}},
        headers=ada.headers,
    )
    assert bad.status_code == 422
    assert {e["loc"][-1] for e in bad.json()["errors"]} >= {"country", "reference"}

    saved = await api.put(
        url(f"/documents/{doc_id}/form"),
        json={"values": {"full_name": "Ada Lovelace", "agree": True, "country": "Peru"}},
        headers=ada.headers,
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["values"] == {"full_name": "Ada Lovelace", "agree": True, "country": "Peru"}
    assert "form.updated" in world.events.types(f"doc:{doc_id}")
    # Merged by name; null clears.
    again = await api.put(
        url(f"/documents/{doc_id}/form"),
        json={"values": {"agree": None}},
        headers=ada.headers,
    )
    assert again.json()["values"]["agree"] is None
    assert again.json()["values"]["full_name"] == "Ada Lovelace"

    # Values survive a new version (page op) because they're keyed by name per document.
    job = await run_job(
        world,
        ada,
        await api.post(url(f"/documents/{doc_id}/compress"), headers=ada.headers),
    )
    assert job["status"] == "succeeded", job
    form2 = (await api.get(url(f"/documents/{doc_id}/form"), headers=ada.headers)).json()
    assert len(form2["fields"]) == 5
    assert form2["values"]["full_name"] == "Ada Lovelace"

    values = widget_values(await exported(world, ada, doc_id, flatten=False))
    assert values["full_name"] == "Ada Lovelace"
    assert values["country"] == "Peru"
    assert values["reference"] == "REF-7"

    flat = await exported(world, ada, doc_id, flatten=True)
    with pymupdf.open(stream=flat, filetype="pdf") as doc:
        page = doc[0]
        assert list(page.widgets()) == []
        assert "Ada Lovelace" in page.get_text()

    activity = (await api.get(url(f"/documents/{doc_id}/activity"), headers=ada.headers)).json()
    assert "document.form_filled" in [a["action"] for a in activity["items"]]


async def test_plain_pdf_has_an_empty_form(world: DocsWorld) -> None:
    ada = await world.user("ada")
    doc_id, _ = await world.upload(ada, world.pdf())
    form = (await world.api.get(url(f"/documents/{doc_id}/form"), headers=ada.headers)).json()
    assert form["fields"] == [] and form["values"] == {}
    r = await world.api.put(
        url(f"/documents/{doc_id}/form"), json={"values": {"x": "y"}}, headers=ada.headers
    )
    assert r.status_code == 422


# ------------------------------------------------------------------ signatures


async def test_signatures_are_saved_placed_and_burned_into_exports(world: DocsWorld) -> None:
    ada, bo = await world.user("ada"), await world.user("bo")
    api = world.api
    drawn = await api.post(
        url("/signatures"),
        json={"kind": "drawn", "strokes": [[[0, 0.6], [0.4, 0.2], [1, 0.8]]], "aspect_ratio": 3},
        headers=ada.headers,
    )
    assert drawn.status_code == 201, drawn.text
    typed = await api.post(
        url("/signatures"), json={"kind": "typed", "text": "Ada Lovelace"}, headers=ada.headers
    )
    assert typed.status_code == 201
    assert (
        await api.post(url("/signatures"), json={"kind": "drawn"}, headers=ada.headers)
    ).status_code == 422
    mine = (await api.get(url("/signatures"), headers=ada.headers)).json()
    assert [s["kind"] for s in mine] == ["typed", "drawn"]
    assert (await api.get(url("/signatures"), headers=bo.headers)).json() == []
    # Someone else's signature: 404, never 403 (ids reveal nothing).
    other = await api.delete(url(f"/signatures/{drawn.json()['id']}"), headers=bo.headers)
    assert other.status_code == 404

    doc_id, _ = await world.upload(ada, world.pdf(pages=1))
    placed = await api.post(
        url(f"/documents/{doc_id}/annotations"),
        json={
            "page_index": 0,
            "type": "signature",
            "geometry": {"rect": [300, 100, 500, 160], "strokes": drawn.json()["strokes"]},
        },
        headers=ada.headers,
    )
    assert placed.status_code == 201, placed.text
    assert placed.json()["geometry"]["strokes"]
    typed_place = await api.post(
        url(f"/documents/{doc_id}/annotations"),
        json={
            "page_index": 0,
            "type": "signature",
            "geometry": {"rect": [300, 200, 500, 240]},
            "content": "Ada Lovelace",
        },
        headers=ada.headers,
    )
    assert typed_place.status_code == 201

    # Commenters may annotate but not sign.
    await api.post(
        url(f"/documents/{doc_id}/permissions"),
        json={"email": "bo@example.com", "role": "commenter"},
        headers=ada.headers,
    )
    denied = await api.post(
        url(f"/documents/{doc_id}/annotations"),
        json={"page_index": 0, "type": "signature", "geometry": {"rect": [1, 1, 50, 20]}},
        headers=bo.headers,
    )
    assert denied.status_code == 403

    # Deleting the saved signature leaves the placed copy alone.
    assert (
        await api.delete(url(f"/signatures/{drawn.json()['id']}"), headers=ada.headers)
    ).status_code == 204
    data = await exported(world, ada, doc_id, flatten=False)
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        page = doc[0]
        assert "Ada Lovelace" in page.get_text()
        assert page.get_drawings()
        assert not any(a.type[1] == "Square" for a in page.annots())


# ------------------------------------------------------------------ OCR and search


async def test_ocr_endpoint_permissions_and_queue(world: DocsWorld) -> None:
    ada, bo = await world.user("ada"), await world.user("bo")
    doc_id, _ = await world.upload(ada, world.pdf())
    api = world.api
    assert (await api.post(url(f"/documents/{doc_id}/ocr"), headers=bo.headers)).status_code == 404
    await api.post(
        url(f"/documents/{doc_id}/permissions"),
        json={"email": "bo@example.com", "role": "viewer"},
        headers=ada.headers,
    )
    assert (await api.post(url(f"/documents/{doc_id}/ocr"), headers=bo.headers)).status_code == 403
    assert (
        await api.post(
            url(f"/documents/{doc_id}/ocr"), json={"language": "x; rm"}, headers=ada.headers
        )
    ).status_code == 422
    r = await api.post(
        url(f"/documents/{doc_id}/ocr"), json={"language": "eng"}, headers=ada.headers
    )
    assert r.status_code == 202
    assert uuid.UUID(r.json()["job_id"]) in world.dispatcher.enqueued


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract not installed")
async def test_scanned_pdf_becomes_searchable(world: DocsWorld) -> None:
    ada, bo = await world.user("ada"), await world.user("bo")
    data = f.scanned_text_pdf(world.tmp / "scan.pdf").read_bytes()
    doc_id, ingest_job = await world.upload(ada, data, name="scan.pdf")
    api = world.api

    doc = (await api.get(url(f"/documents/{doc_id}"), headers=ada.headers)).json()
    assert doc["is_scanned"] is True
    ingest = (await api.get(url(f"/jobs/{ingest_job}"), headers=ada.headers)).json()
    ocr_job = ingest["result"]["ocr_job_id"]
    assert ocr_job, ingest
    before = (await api.get(url("/search"), params={"q": "zanzibar"}, headers=ada.headers)).json()
    assert before["pages"] == []

    job = await finish(world, ada, ocr_job)
    assert job["status"] == "succeeded", job
    doc = (await api.get(url(f"/documents/{doc_id}"), headers=ada.headers)).json()
    assert doc["is_scanned"] is False
    assert doc["current_version"]["version_number"] == 2

    found = (await api.get(url("/search"), params={"q": "zanzibar"}, headers=ada.headers)).json()
    assert [(p["document_id"], p["page_number"]) for p in found["pages"]] == [(doc_id, 1)]
    hit = found["pages"][0]
    assert [hit["snippet"][a:b].lower() for a, b in hit["highlights"]] == ["zanzibar"]
    # Search never shows what you can't open.
    other = (await api.get(url("/search"), params={"q": "zanzibar"}, headers=bo.headers)).json()
    assert other["pages"] == [] and other["documents"] == []


async def test_search_names_and_text_with_permissions(world: DocsWorld) -> None:
    ada, bo = await world.user("ada"), await world.user("bo")
    doc_id, _ = await world.upload(ada, world.pdf(pages=3), name="Quarterly report.pdf")
    await world.upload(ada, world.pdf(pages=1), name="Holiday plan.pdf")
    api = world.api

    r = await api.get(url("/search"), params={"q": "quarterly"}, headers=ada.headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [d["name"] for d in body["documents"]] == ["Quarterly report.pdf"]
    # The fixture's text says "quarterly invoice" on every page: pages of both documents hit.
    assert {p["page_number"] for p in body["pages"] if p["document_id"] == doc_id} == {1, 2, 3}
    assert all(
        p["snippet"][a:b].lower() == "quarterly" for p in body["pages"] for a, b in p["highlights"]
    )

    typo = (await api.get(url("/search"), params={"q": "Quartely"}, headers=ada.headers)).json()
    assert [d["name"] for d in typo["documents"]] == ["Quarterly report.pdf"]

    assert (
        await api.get(url("/search"), params={"q": "quarterly"}, headers=bo.headers)
    ).json() == {"query": "quarterly", "documents": [], "pages": []}
    shared = await api.post(
        url(f"/documents/{doc_id}/permissions"),
        json={"email": "bo@example.com", "role": "viewer"},
        headers=ada.headers,
    )
    assert shared.status_code == 201
    now = (await api.get(url("/search"), params={"q": "quarterly"}, headers=bo.headers)).json()
    assert [d["id"] for d in now["documents"]] == [doc_id]
    assert {p["document_id"] for p in now["pages"]} == {doc_id}

    # Scoping to someone else's workspace is a 404; bad queries are 422.
    scoped = await api.get(
        url("/search"),
        params={"q": "quarterly", "workspace_id": ada.workspace_id},
        headers=bo.headers,
    )
    assert scoped.status_code == 404
    assert (
        await api.get(url("/search"), params={"q": "q"}, headers=ada.headers)
    ).status_code == 422
    # Query syntax is never an error: websearch_to_tsquery accepts anything.
    odd = await api.get(url("/search"), params={"q": '"unclosed OR -'}, headers=ada.headers)
    assert odd.status_code == 200


async def test_scan_detection_without_ocr_still_ready(world: DocsWorld) -> None:
    ada = await world.user("ada")
    data = f.image_only_pdf(world.tmp / "blank.pdf").read_bytes()
    doc_id, _ = await world.upload(ada, data, name="blank.pdf")
    doc = (await world.api.get(url(f"/documents/{doc_id}"), headers=ada.headers)).json()
    assert doc["status"] == "ready" and doc["is_scanned"] is True
