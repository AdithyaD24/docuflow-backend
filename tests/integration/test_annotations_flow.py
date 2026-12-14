"""Phase 4 on real Postgres + object storage: annotations (positions, rev/If-Match, undo,
resync), the permission matrix, comment threads with @mentions, and XFDF round trips."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Notification
from app.models.enums import DocumentRole
from tests.integration.world import Actor, DocsWorld

pytestmark = pytest.mark.integration

HIGHLIGHT: dict[str, Any] = {
    "page_index": 0,
    "type": "highlight",
    "geometry": {"rects": [[72.25, 700.5, 300, 712.75]]},
    "style": {"color": "#ffd400", "opacity": 0.4},
}


async def ready_doc(world: DocsWorld, owner: Actor, **pdf: Any) -> str:
    doc_id, _ = await world.upload(owner, world.pdf(**pdf))
    return doc_id


async def create(world: DocsWorld, who: Actor, doc_id: str, body: dict[str, Any]) -> Any:
    return await world.api.post(
        f"/api/v1/documents/{doc_id}/annotations", json=body, headers=who.headers
    )


# ------------------------------------------------------------------ annotations


async def test_lifecycle_positions_rev_and_events(world: DocsWorld) -> None:
    ada = await world.user("ada")
    doc_id = await ready_doc(world, ada, pages=3, rotate_last=90)
    api = world.api

    r = await create(world, ada, doc_id, HIGHLIGHT)
    assert r.status_code == 201, r.text
    a = r.json()
    assert r.headers["etag"] == '"1"'
    assert a["geometry"] == {"rects": [[72.25, 700.5, 300.0, 712.75]]}  # PDF points, as sent
    assert a["author"]["name"] == "ada" and a["rev"] == 1

    # A shape on the rotated last page is stored unrotated; the page reports its /Rotate.
    ink = {"page_index": 2, "type": "ink", "geometry": {"paths": [[[10, 20], [30, 40.5]]]}}
    r = await create(world, ada, doc_id, ink)
    assert r.status_code == 201, r.text
    detail = (await api.get(f"/api/v1/documents/{doc_id}", headers=ada.headers)).json()
    assert detail["pages"][2]["rotation"] == 90
    listed = await api.get(
        f"/api/v1/documents/{doc_id}/annotations?page_index=2", headers=ada.headers
    )
    assert [x["geometry"] for x in listed.json()["items"]] == [
        {"paths": [[[10.0, 20.0], [30.0, 40.5]]]}
    ]

    url = f"/api/v1/annotations/{a['id']}"
    assert (await api.patch(url, json={"content": "x"}, headers=ada.headers)).status_code == 428
    stale = await api.patch(url, json={"content": "x"}, headers=ada.headers | {"If-Match": '"7"'})
    assert stale.status_code == 412 and stale.json()["code"] == "etag_mismatch"
    moved = await api.patch(
        url,
        json={"geometry": {"rects": [[80, 600, 10, 612]]}, "content": "note"},
        headers=ada.headers | {"If-Match": '"1"'},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["geometry"] == {"rects": [[10.0, 600.0, 80.0, 612.0]]}
    assert moved.json()["rev"] == 2 and moved.headers["etag"] == '"2"'
    bad = await api.patch(
        url, json={"geometry": {"rect": [0, 0, 1, 1]}}, headers=ada.headers | {"If-Match": '"2"'}
    )
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_geometry"

    synced_at = listed.json()["synced_at"]
    assert (await api.delete(url, headers=ada.headers)).status_code == 204
    assert (await api.get(url, headers=ada.headers)).status_code == 404
    live = await api.get(f"/api/v1/documents/{doc_id}/annotations", headers=ada.headers)
    assert [x["type"] for x in live.json()["items"]] == ["ink"]
    delta = await api.get(
        f"/api/v1/documents/{doc_id}/annotations", params={"since": synced_at}, headers=ada.headers
    )
    tombstone = next(x for x in delta.json()["items"] if x["id"] == a["id"])
    assert tombstone["deleted_at"] is not None and tombstone["rev"] == 3

    restored = await api.post(f"{url}/restore", headers=ada.headers)  # undo
    assert restored.status_code == 200 and restored.json()["rev"] == 4

    assert world.events.types(f"doc:{doc_id}") == [
        "annotation.created",
        "annotation.created",
        "annotation.updated",
        "annotation.deleted",
        "annotation.created",
    ]


async def test_create_validation_and_client_ids(world: DocsWorld) -> None:
    ada = await world.user("ada")
    bo = await world.user("bo")
    doc_id = await ready_doc(world, ada, pages=2)
    await world.share(doc_id, bo, DocumentRole.EDITOR, ada)

    out_of_range = await create(world, ada, doc_id, HIGHLIGHT | {"page_index": 2})
    assert out_of_range.status_code == 422 and out_of_range.json()["code"] == "page_out_of_range"
    wrong_shape = await create(world, ada, doc_id, HIGHLIGHT | {"geometry": {"rect": [0, 0, 1, 1]}})
    assert wrong_shape.status_code == 422
    bad_style = await create(world, ada, doc_id, HIGHLIGHT | {"style": {"color": "javascript:"}})
    assert bad_style.status_code == 422
    bad_doc = await world.api.post(
        "/api/v1/documents/not-a-uuid/annotations", json=HIGHLIGHT, headers=ada.headers
    )
    assert bad_doc.status_code == 422
    anon = await world.api.post(f"/api/v1/documents/{doc_id}/annotations", json=HIGHLIGHT)
    assert anon.status_code == 401

    client_id = str(uuid.uuid4())
    first = await create(world, ada, doc_id, HIGHLIGHT | {"id": client_id})
    again = await create(world, ada, doc_id, HIGHLIGHT | {"id": client_id})
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["id"] == client_id
    taken = await create(world, bo, doc_id, HIGHLIGHT | {"id": client_id})
    assert taken.status_code == 409 and taken.json()["code"] == "annotation_id_taken"


async def test_permission_matrix(world: DocsWorld) -> None:
    owner = await world.user("owner")
    viewer = await world.user("viewer")
    commenter = await world.user("commenter")
    editor = await world.user("editor")
    outsider = await world.user("outsider")
    doc_id = await ready_doc(world, owner)
    await world.share(doc_id, viewer, DocumentRole.VIEWER, owner)
    await world.share(doc_id, commenter, DocumentRole.COMMENTER, owner)
    await world.share(doc_id, editor, DocumentRole.EDITOR, owner)
    api = world.api
    listing = f"/api/v1/documents/{doc_id}/annotations"

    assert (await api.get(listing, headers=viewer.headers)).status_code == 200
    assert (await api.get(listing, headers=outsider.headers)).status_code == 404
    assert (await create(world, viewer, doc_id, HIGHLIGHT)).status_code == 403
    assert (await create(world, outsider, doc_id, HIGHLIGHT)).status_code == 404

    mine = (await create(world, commenter, doc_id, HIGHLIGHT)).json()
    theirs = (await create(world, owner, doc_id, HIGHLIGHT)).json()
    patch = {"content": "edited"}
    own = await api.patch(
        f"/api/v1/annotations/{mine['id']}",
        json=patch,
        headers=commenter.headers | {"If-Match": '"1"'},
    )
    assert own.status_code == 200
    other = await api.patch(
        f"/api/v1/annotations/{theirs['id']}",
        json=patch,
        headers=commenter.headers | {"If-Match": '"1"'},
    )
    assert other.status_code == 403
    by_editor = await api.patch(
        f"/api/v1/annotations/{theirs['id']}",
        json=patch,
        headers=editor.headers | {"If-Match": '"1"'},
    )
    assert by_editor.status_code == 200
    hidden = await api.get(f"/api/v1/annotations/{theirs['id']}", headers=outsider.headers)
    assert hidden.status_code == 404 and hidden.json()["code"] == "annotation_not_found"

    redaction = HIGHLIGHT | {"type": "redaction"}
    assert (await create(world, commenter, doc_id, redaction)).status_code == 403
    assert (await create(world, editor, doc_id, redaction)).status_code == 201


# ------------------------------------------------------------------ comments


async def test_threads_mentions_and_resolution(world: DocsWorld, db: AsyncSession) -> None:
    ada = await world.user("ada")
    bo = await world.user("bo")
    viewer = await world.user("vi")
    outsider = await world.user("zed")
    doc_id = await ready_doc(world, ada)
    await world.share(doc_id, bo, DocumentRole.COMMENTER, ada)
    await world.share(doc_id, viewer, DocumentRole.VIEWER, ada)
    api = world.api
    a = (await create(world, ada, doc_id, HIGHLIGHT)).json()

    people = await api.get(f"/api/v1/documents/{doc_id}/mentionable?q=b", headers=ada.headers)
    assert [p["name"] for p in people.json()] == ["bo"]

    body = f"@[bo](user:{bo.id}) please check; @[zed](user:{outsider.id}) can't see this"
    r = await api.post(
        f"/api/v1/documents/{doc_id}/threads",
        json={"annotation_id": a["id"], "body": body},
        headers=ada.headers,
    )
    assert r.status_code == 201, r.text
    thread = r.json()
    assert thread["page_index"] == 0 and thread["annotation_id"] == a["id"]
    assert thread["comments"][0]["mentions"] == [bo.id]  # the outsider is silently dropped
    notes = (await db.scalars(select(Notification))).all()
    assert [(str(n.user_id), n.type) for n in notes] == [(bo.id, "comment.mention")]
    assert notes[0].payload["excerpt"].startswith("@bo please check")
    assert "notification.new" in world.events.types(f"user:{bo.id}")
    assert world.events.types(f"user:{outsider.id}") == []

    tid = thread["id"]
    assert (
        await api.post(
            f"/api/v1/threads/{tid}/comments", json={"body": "hi"}, headers=viewer.headers
        )
    ).status_code == 403
    reply = await api.post(
        f"/api/v1/threads/{tid}/comments", json={"body": "Looks good"}, headers=bo.headers
    )
    assert reply.status_code == 201
    assert (
        await api.post(f"/api/v1/threads/{tid}/comments", json={"body": " "}, headers=bo.headers)
    ).status_code == 422

    resolved = await api.post(f"/api/v1/threads/{tid}/resolve", headers=bo.headers)
    assert resolved.json()["resolved_by"] == bo.id
    open_threads = await api.get(
        f"/api/v1/documents/{doc_id}/threads?status=open", headers=viewer.headers
    )
    assert open_threads.json() == []
    await api.post(
        f"/api/v1/threads/{tid}/comments", json={"body": "one more"}, headers=ada.headers
    )
    listed = (await api.get(f"/api/v1/documents/{doc_id}/threads", headers=viewer.headers)).json()
    assert listed[0]["resolved_at"] is None  # a reply reopens
    assert [c["body"] for c in listed[0]["comments"]] == [body, "Looks good", "one more"]

    cid = reply.json()["id"]
    assert (
        await api.patch(f"/api/v1/comments/{cid}", json={"body": "x"}, headers=ada.headers)
    ).status_code == 403
    edited = await api.patch(f"/api/v1/comments/{cid}", json={"body": "LGTM"}, headers=bo.headers)
    assert edited.json()["edited_at"] is not None
    assert (await api.delete(f"/api/v1/comments/{cid}", headers=ada.headers)).status_code == 204
    listed = (await api.get(f"/api/v1/documents/{doc_id}/threads", headers=ada.headers)).json()
    deleted = listed[0]["comments"][1]
    assert deleted["deleted"] is True and deleted["body"] == "" and deleted["mentions"] == []

    page_thread = await api.post(
        f"/api/v1/documents/{doc_id}/threads",
        json={"page_index": 9, "body": "wrong page"},
        headers=ada.headers,
    )
    assert page_thread.status_code == 422
    missing = await api.post(
        f"/api/v1/threads/{uuid.uuid4()}/comments", json={"body": "x"}, headers=ada.headers
    )
    assert missing.status_code == 404


# ------------------------------------------------------------------ XFDF


async def test_xfdf_export_import_round_trip(world: DocsWorld) -> None:
    ada = await world.user("ada")
    source = await ready_doc(world, ada)
    target = await ready_doc(world, ada)
    api = world.api
    shapes = [
        HIGHLIGHT,
        {"page_index": 1, "type": "note", "geometry": {"rect": [10, 10, 30, 30]}, "content": "n"},
        {"page_index": 2, "type": "arrow", "geometry": {"start": [0, 0], "end": [50, 60]}},
    ]
    for body in shapes:
        assert (await create(world, ada, source, body)).status_code == 201

    exported = await api.get(
        f"/api/v1/documents/{source}/annotations/export.xfdf", headers=ada.headers
    )
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith("application/vnd.adobe.xfdf")
    assert 'filename="contract.xfdf"' in exported.headers["content-disposition"]

    imported = await api.post(
        f"/api/v1/documents/{target}/annotations/import",
        content=exported.content,
        headers=ada.headers | {"Content-Type": "application/vnd.adobe.xfdf"},
    )
    assert imported.status_code == 201, imported.text
    assert imported.json() | {"skipped": []} == {"imported": 3, "skipped": [], "skipped_count": 0}
    items = (await api.get(f"/api/v1/documents/{target}/annotations", headers=ada.headers)).json()
    assert [(x["page_index"], x["type"], x["geometry"]) for x in items["items"]] == [
        (0, "highlight", {"rects": [[72.25, 700.5, 300.0, 712.75]]}),
        (1, "note", {"rect": [10.0, 10.0, 30.0, 30.0]}),
        (2, "arrow", {"start": [0.0, 0.0], "end": [50.0, 60.0]}),
    ]
    assert "annotations.imported" in world.events.types(f"doc:{target}")

    xxe = (
        b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
        b"<xfdf><annots/></xfdf>"
    )
    r = await api.post(
        f"/api/v1/documents/{target}/annotations/import", content=xxe, headers=ada.headers
    )
    assert r.status_code == 400 and r.json()["code"] == "invalid_xfdf"
    big = b"<xfdf>" + b" " * (2 * 1024 * 1024) + b"</xfdf>"
    r = await api.post(
        f"/api/v1/documents/{target}/annotations/import", content=big, headers=ada.headers
    )
    assert r.status_code == 413
