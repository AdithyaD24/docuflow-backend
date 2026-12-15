"""Phase 7 end to end on real Postgres + MinIO: sharing by email with roles, invitations for
people without an account, share links (password, expiry, revoke, guests), activity feeds,
permanent redaction and password-protected export."""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pikepdf
import pymupdf
import pytest

from app.core.config import get_settings
from app.core.security import TokenPurpose, create_token
from app.worker.pipelines.pdf_ops import PdfOpRun
from app.worker.tasks.ingest import default_deps
from tests.conftest import PASSWORD
from tests.integration.world import Actor, DocsWorld

pytestmark = pytest.mark.integration

HIGHLIGHT: dict[str, Any] = {
    "page_index": 0,
    "type": "highlight",
    "geometry": {"rects": [[72, 700, 300, 712]]},
}


def url(path: str) -> str:
    return f"/api/v1{path}"


async def share(
    world: DocsWorld, owner: Actor, doc_id: str, email: str, role: str = "viewer"
) -> httpx.Response:
    return await world.api.post(
        url(f"/documents/{doc_id}/permissions"),
        json={"email": email, "role": role},
        headers=owner.headers,
    )


async def run_job(world: DocsWorld, who: Actor, r: httpx.Response) -> dict[str, Any]:
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    PdfOpRun(uuid.UUID(job_id), default_deps()).run()
    job: dict[str, Any] = (await world.api.get(url(f"/jobs/{job_id}"), headers=who.headers)).json()
    return job


async def fetch(link: str) -> bytes:
    async with httpx.AsyncClient() as raw:
        r = await raw.get(link)
        assert r.status_code == 200
        return r.content


# ------------------------------------------------------------------ people


async def test_roles_viewer_cannot_annotate(world: DocsWorld) -> None:
    ada, bo = await world.user("ada"), await world.user("bo")
    doc_id, _ = await world.upload(ada, world.pdf())
    api = world.api

    r = await share(world, ada, doc_id, "bo@example.com", "viewer")
    assert r.status_code == 201, r.text
    perm = r.json()
    assert perm["person"]["name"] == "bo" and perm["role"] == "viewer"
    assert "notification.new" in world.events.types(f"user:{bo.id}")

    detail = await api.get(url(f"/documents/{doc_id}"), headers=bo.headers)
    assert detail.json()["my_permission"] == "viewer"
    denied = await api.post(
        url(f"/documents/{doc_id}/annotations"), json=HIGHLIGHT, headers=bo.headers
    )
    assert denied.status_code == 403  # Phase 7 acceptance: viewers can't annotate
    assert (await share(world, ada, doc_id, "bo@example.com")).status_code == 409
    assert (await share(world, bo, doc_id, "zed@example.com")).status_code == 403
    assert (
        await api.post(
            url(f"/documents/{doc_id}/permissions"),
            json={"email": "x@example.com", "role": "owner"},
            headers=ada.headers,
        )
    ).status_code == 422

    up = await api.patch(
        url(f"/documents/{doc_id}/permissions/{perm['id']}"),
        json={"role": "commenter"},
        headers=ada.headers,
    )
    assert up.status_code == 200 and up.json()["role"] == "commenter"
    ok = await api.post(url(f"/documents/{doc_id}/annotations"), json=HIGHLIGHT, headers=bo.headers)
    assert ok.status_code == 201

    access = (await api.get(url(f"/documents/{doc_id}/access"), headers=ada.headers)).json()
    assert access["owner"]["name"] == "ada"
    assert [p["role"] for p in access["people"]] == ["commenter"]
    assert (
        await api.get(url(f"/documents/{doc_id}/access"), headers=bo.headers)
    ).status_code == 403

    gone = await api.delete(
        url(f"/documents/{doc_id}/permissions/{perm['id']}"), headers=ada.headers
    )
    assert gone.status_code == 204
    assert (await api.get(url(f"/documents/{doc_id}"), headers=bo.headers)).status_code == 404


async def test_invitation_is_claimed_after_email_verification(world: DocsWorld) -> None:
    ada = await world.user("ada")
    doc_id, _ = await world.upload(ada, world.pdf())
    api = world.api

    r = await share(world, ada, doc_id, "Cy@Example.com", "editor")
    assert r.status_code == 201, r.text
    assert r.json()["person"] is None and r.json()["email"] == "cy@example.com"
    assert (await share(world, ada, doc_id, "cy@example.com")).status_code == 409

    cy = await world.user("cy")
    # Signing up with the address is not enough: it must be verified first.
    assert (await api.get(url(f"/documents/{doc_id}"), headers=cy.headers)).status_code == 404
    token, _ = create_token(
        get_settings(),
        subject=uuid.UUID(cy.id),
        purpose=TokenPurpose.VERIFY_EMAIL,
        ttl_seconds=600,
        extra={"email": "cy@example.com"},
    )
    assert (await api.post(url("/auth/verify-email"), json={"token": token})).status_code == 204
    detail = await api.get(url(f"/documents/{doc_id}"), headers=cy.headers)
    assert detail.status_code == 200 and detail.json()["my_permission"] == "editor"


# ------------------------------------------------------------------ links


async def test_share_links_guests_members_and_revocation(world: DocsWorld) -> None:
    ada, bo = await world.user("ada"), await world.user("bo")
    doc_id, _ = await world.upload(ada, world.pdf(pages=2))
    api = world.api
    await api.post(url(f"/documents/{doc_id}/annotations"), json=HIGHLIGHT, headers=ada.headers)

    expires = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    made = await api.post(
        url(f"/documents/{doc_id}/share-links"),
        json={"role": "commenter", "password": "open sesame", "expires_at": expires},
        headers=ada.headers,
    )
    assert made.status_code == 201, made.text
    link = made.json()
    token = link["token"]
    assert link["has_password"] and link["role"] == "commenter"
    assert (
        "token"
        not in (await api.get(url(f"/documents/{doc_id}/access"), headers=ada.headers)).json()[
            "links"
        ][0]
    )

    info = await api.post(url("/share/info"), json={"token": token})
    assert info.json() == {
        "document_name": "contract.pdf",
        "role": "commenter",
        "requires_password": True,
        "expires_at": info.json()["expires_at"],
    }
    wrong = await api.post(url("/share/open"), json={"token": token, "password": "nope"})
    assert wrong.status_code == 401
    bogus = await api.post(url("/share/info"), json={"token": "x" * 43})
    assert bogus.status_code == 404

    # A guest gets a share token: read-only, whatever the link's role.
    guest = await api.post(url("/share/open"), json={"token": token, "password": "open sesame"})
    assert guest.status_code == 200 and guest.json()["mode"] == "guest", guest.text
    g = {"X-Share-Token": guest.json()["share_token"]}
    doc = await api.get(url("/share/session/document"), headers=g)
    assert doc.status_code == 200 and doc.json()["my_permission"] == "viewer"
    assert len(doc.json()["pages"]) == 2
    view = await api.get(url("/share/session/view"), headers=g)
    assert view.status_code == 200
    assert (await fetch(view.json()["url"])).startswith(b"%PDF")
    notes = await api.get(url("/share/session/annotations"), headers=g)
    assert len(notes.json()["items"]) == 1
    assert (await api.get(url("/share/session/threads"), headers=g)).json() == []
    assert (await api.get(url("/share/session/document"))).status_code == 401
    # The share token is not an access token.
    assert (
        await api.get(
            url(f"/documents/{doc_id}"), headers={"Authorization": f"Bearer {g['X-Share-Token']}"}
        )
    ).status_code == 401

    # Signed in, the link grants its role, tied to the link.
    member = await api.post(
        url("/share/open"), json={"token": token, "password": "open sesame"}, headers=bo.headers
    )
    assert member.json()["mode"] == "member" and member.json()["share_token"] is None
    assert (await api.get(url(f"/documents/{doc_id}"), headers=bo.headers)).json()[
        "my_permission"
    ] == "commenter"
    people = (await api.get(url(f"/documents/{doc_id}/access"), headers=ada.headers)).json()[
        "people"
    ]
    assert people[0]["via_link"] is True

    revoked = await api.delete(
        url(f"/documents/{doc_id}/share-links/{link['id']}"), headers=ada.headers
    )
    assert revoked.status_code == 200 and revoked.json()["revoked_at"]
    assert (await api.get(url("/share/session/document"), headers=g)).status_code == 401
    assert (await api.get(url(f"/documents/{doc_id}"), headers=bo.headers)).status_code == 404
    assert (await api.post(url("/share/info"), json={"token": token})).status_code == 404


async def test_link_open_is_rate_limited(world: DocsWorld) -> None:
    ada = await world.user("ada")
    doc_id, _ = await world.upload(ada, world.pdf())
    token = (
        await world.api.post(
            url(f"/documents/{doc_id}/share-links"),
            json={"password": "open sesame"},
            headers=ada.headers,
        )
    ).json()["token"]
    codes = [
        (
            await world.api.post(url("/share/open"), json={"token": token, "password": f"guess{i}"})
        ).status_code
        for i in range(get_settings().share_link_rate_limit_per_minute + 1)
    ]
    assert set(codes[:-1]) == {401}
    assert codes[-1] == 429


# ------------------------------------------------------------------ activity


async def test_activity_feeds(world: DocsWorld) -> None:
    ada, bo = await world.user("ada"), await world.user("bo")
    doc_id, _ = await world.upload(ada, world.pdf())
    await share(world, ada, doc_id, "bo@example.com", "viewer")
    api = world.api
    await api.get(url(f"/documents/{doc_id}/download"), headers=bo.headers)

    feed = await api.get(
        url(f"/documents/{doc_id}/activity"), params={"limit": 2}, headers=ada.headers
    )
    assert feed.status_code == 200, feed.text
    page1 = feed.json()
    assert [i["action"] for i in page1["items"]] == ["document.downloaded", "document.shared"]
    assert page1["items"][0]["actor"]["name"] == "bo"
    assert page1["items"][0]["ip"] is None
    page2 = await api.get(
        url(f"/documents/{doc_id}/activity"),
        params={"limit": 50, "cursor": page1["next_cursor"]},
        headers=ada.headers,
    )
    assert "document.uploaded" in [i["action"] for i in page2.json()["items"]]
    assert (
        await api.get(url(f"/documents/{doc_id}/activity"), headers=bo.headers)
    ).status_code == 403

    ws = await api.get(url(f"/workspaces/{ada.workspace_id}/activity"), headers=ada.headers)
    assert ws.status_code == 200 and ws.json()["items"]
    assert (
        await api.get(url(f"/workspaces/{ada.workspace_id}/activity"), headers=bo.headers)
    ).status_code == 404


# ------------------------------------------------------------------ redaction & protection


async def test_redaction_is_permanent(world: DocsWorld) -> None:
    ada, bo = await world.user("ada"), await world.user("bo")
    doc_id, _ = await world.upload(ada, world.pdf(pages=2))
    api = world.api
    await share(world, ada, doc_id, "bo@example.com", "editor")
    # Page 1's text sits at y=72 from the top of a 792 pt page: PDF y ≈ 712..726.
    mark = {
        "page_index": 0,
        "type": "redaction",
        "geometry": {"rects": [[50, 700, 600, 760]]},
    }
    assert (
        await api.post(url(f"/documents/{doc_id}/annotations"), json=mark, headers=ada.headers)
    ).status_code == 201
    await api.post(
        url(f"/documents/{doc_id}/annotations"),
        json=HIGHLIGHT | {"page_index": 1},
        headers=ada.headers,
    )

    # Purging history is owner-only; an editor may redact while keeping it.
    assert (
        await api.post(url(f"/documents/{doc_id}/redact"), headers=bo.headers)
    ).status_code == 403
    job = await run_job(
        world, ada, await api.post(url(f"/documents/{doc_id}/redact"), headers=ada.headers)
    )
    assert job["status"] == "succeeded", job
    assert job["result"]["annotations_removed"] == 1
    assert job["result"]["purged_versions"] == [1]

    versions = (await api.get(url(f"/documents/{doc_id}/versions"), headers=ada.headers)).json()
    assert [v["version_number"] for v in versions] == [2]
    link = (await api.get(url(f"/documents/{doc_id}/download"), headers=ada.headers)).json()["url"]
    data = await fetch(link)
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        assert "Page 1: quarterly" not in pdf[0].get_text()
        assert "Page 2: quarterly" in pdf[1].get_text()
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for obj in pdf.objects:
            if isinstance(obj, pikepdf.Stream):
                assert b"Page 1:" not in obj.read_bytes()
    left = (await api.get(url(f"/documents/{doc_id}/annotations"), headers=ada.headers)).json()
    assert [a["type"] for a in left["items"]] == ["highlight"]

    nothing = await run_job(
        world,
        bo,
        await api.post(
            url(f"/documents/{doc_id}/redact"), json={"purge_history": False}, headers=bo.headers
        ),
    )
    assert nothing["status"] == "failed"
    assert nothing["result"]["code"] == "nothing_to_redact"


async def test_password_protected_export(world: DocsWorld) -> None:
    ada = await world.user("ada")
    doc_id, _ = await world.upload(ada, world.pdf())
    api = world.api
    assert (
        await api.post(
            url(f"/documents/{doc_id}/export"), json={"password": "123"}, headers=ada.headers
        )
    ).status_code == 422
    job = await run_job(
        world,
        ada,
        await api.post(
            url(f"/documents/{doc_id}/export"), json={"password": PASSWORD}, headers=ada.headers
        ),
    )
    assert job["status"] == "succeeded" and job["result"]["protected"] is True, job
    link = (await api.get(url(f"/jobs/{job['id']}/download"), headers=ada.headers)).json()["url"]
    data = await fetch(link)
    with pytest.raises(pikepdf.PasswordError):
        pikepdf.open(io.BytesIO(data))
    with pikepdf.open(io.BytesIO(data), password=PASSWORD) as pdf:
        assert pdf.encryption.R == 6
