"""Notifications: the inbox API (list, unread filter, paging, mark read: 401/422 and scoping),
email rendering (links, header safety), delivery and the workspace "added you" notice."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from app.db.uuid7 import uuid7
from app.models import Notification, User
from app.services.notifications import MEMBER_ADDED, MENTION, Notifier, render_email
from tests.conftest import Actor, FakeWorld, MakeUser
from tests.fakes import FakeEvents, FakeMailer

URL = "/api/v1/notifications"


def note(user_id: uuid.UUID, type_: str = MENTION, **payload: Any) -> Notification:
    return Notification(
        id=uuid7(),
        user_id=user_id,
        type=type_,
        payload=payload,
        read_at=None,
        created_at=datetime.now(UTC),
    )


def seed(world: FakeWorld, who: Actor, n: int) -> list[Notification]:
    notes = [note(who.user.id, excerpt=f"#{i}") for i in range(n)]
    for x in notes:
        world.db.notifications[x.id] = x
    return notes


# ------------------------------------------------------------------ inbox API


async def test_inbox_lists_newest_first_with_paging_and_unread_count(
    api: httpx.AsyncClient, world: FakeWorld, make_user: MakeUser
) -> None:
    ada, bob = await make_user("ada"), await make_user("bob")
    notes = seed(world, ada, 3)
    seed(world, bob, 2)

    r = await api.get(f"{URL}?limit=2", headers=ada.headers)
    assert r.status_code == 200, r.text
    page = r.json()
    assert [i["payload"]["excerpt"] for i in page["items"]] == ["#2", "#1"]
    assert page["unread_count"] == 3 and page["next_cursor"]
    rest = (await api.get(f"{URL}?cursor={page['next_cursor']}", headers=ada.headers)).json()
    assert [i["id"] for i in rest["items"]] == [str(notes[0].id)]
    assert rest["next_cursor"] is None
    assert (await api.get(URL, headers=bob.headers)).json()["unread_count"] == 2


async def test_mark_read_by_id_only_touches_my_own(
    api: httpx.AsyncClient, world: FakeWorld, make_user: MakeUser
) -> None:
    ada, bob = await make_user("ada"), await make_user("bob")
    mine = seed(world, ada, 3)
    theirs = seed(world, bob, 1)

    r = await api.post(
        f"{URL}/read", json={"ids": [str(mine[0].id), str(theirs[0].id)]}, headers=ada.headers
    )
    assert r.status_code == 200 and r.json() == {"unread_count": 2}
    assert theirs[0].read_at is None  # someone else's id is ignored, not an error
    unread = (await api.get(f"{URL}?unread=true", headers=ada.headers)).json()
    assert {i["id"] for i in unread["items"]} == {str(mine[1].id), str(mine[2].id)}
    read = (await api.get(URL, headers=ada.headers)).json()["items"]
    assert next(i for i in read if i["id"] == str(mine[0].id))["read_at"] is not None

    r = await api.post(f"{URL}/read", json={"all": True}, headers=ada.headers)
    assert r.json() == {"unread_count": 0}
    assert (await api.get(URL, headers=bob.headers)).json()["unread_count"] == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"all": False},
        {"all": True, "ids": []},
        {"ids": ["nope"]},
        {"ids": [str(uuid.uuid4()) for _ in range(101)]},
    ],
)
async def test_mark_read_validation(
    api: httpx.AsyncClient, make_user: MakeUser, body: dict[str, Any]
) -> None:
    ada = await make_user("ada")
    r = await api.post(f"{URL}/read", json=body, headers=ada.headers)
    assert r.status_code == 422, r.text


async def test_inbox_needs_auth_and_a_valid_cursor(
    api: httpx.AsyncClient, make_user: MakeUser
) -> None:
    assert (await api.get(URL)).status_code == 401
    assert (await api.post(f"{URL}/read", json={"all": True})).status_code == 401
    ada = await make_user("ada")
    r = await api.get(f"{URL}?cursor=%%%", headers=ada.headers)
    assert r.status_code == 400 and r.json()["code"] == "invalid_cursor"


# ------------------------------------------------------------------ workspace notice


async def test_adding_a_member_notifies_and_emails_them(
    api: httpx.AsyncClient, world: FakeWorld, make_user: MakeUser
) -> None:
    ada, bob = await make_user("ada"), await make_user("bob")
    ws = (await api.post("/api/v1/workspaces", json={"name": "Legal"}, headers=ada.headers)).json()
    r = await api.post(
        f"/api/v1/workspaces/{ws['id']}/members",
        json={"email": "bob@example.com", "role": "editor"},
        headers=ada.headers,
    )
    assert r.status_code == 201, r.text

    inbox = (await api.get(URL, headers=bob.headers)).json()
    assert inbox["unread_count"] == 1
    item = inbox["items"][0]
    assert item["type"] == MEMBER_ADDED
    assert item["payload"] == {
        "workspace_id": ws["id"],
        "workspace_name": "Legal",
        "role": "editor",
        "actor": {"id": str(ada.user.id), "name": "Ada"},
    }
    channel, event, data = world.events.sent[-1]
    assert (channel, event) == (f"user:{bob.user.id}", "notification.new")
    assert data["id"] == item["id"]
    mail = world.mailer.last_to("bob@example.com")
    assert mail.subject == "Ada added you to Legal"
    assert f"/?workspace={ws['id']}" in mail.body

    # A refused add notifies nobody.
    again = await api.post(
        f"/api/v1/workspaces/{ws['id']}/members",
        json={"email": "bob@example.com", "role": "editor"},
        headers=ada.headers,
    )
    assert again.status_code == 409
    assert (await api.get(URL, headers=bob.headers)).json()["unread_count"] == 1


# ------------------------------------------------------------------ rendering and delivery


def test_mention_email_links_to_the_thread() -> None:
    n = note(
        uuid.uuid4(),
        document_id="d1",
        document_name="Contract.pdf",
        thread_id="t1",
        actor={"id": "u", "name": "Ada"},
        excerpt="please check §4",
    )
    subject, body = render_email(n, "https://app.example/") or ("", "")
    assert subject == "Ada mentioned you in Contract.pdf"
    assert "please check §4" in body
    assert "https://app.example/d/d1?thread=t1" in body


def test_email_subject_is_header_safe_and_bounded() -> None:
    n = note(
        uuid.uuid4(),
        document_name="evil\r\nBcc: victim@example.com " + "x" * 300,
        actor={"name": "Mallory\nX-Injected: 1"},
        document_id="d/../x",
        thread_id="t?a=1",
    )
    subject, body = render_email(n, "https://app.example") or ("", "")
    assert "\n" not in subject and "\r" not in subject and len(subject) <= 150
    assert "/d/d%2F..%2Fx?thread=t%3Fa%3D1" in body  # ids cannot rewrite the link


def test_other_types_stay_in_app() -> None:
    assert render_email(note(uuid.uuid4(), "document.failed"), "https://a") is None


class BrokenMailer:
    def send(self, *, to: str, subject: str, body: str) -> None:
        raise ConnectionError("broker down")


def user(active: bool = True) -> User:
    return User(id=uuid.uuid4(), email="u@example.com", name="U", is_active=active)


async def test_notifier_publishes_and_emails_active_recipients_only() -> None:
    events, mailer = FakeEvents(), FakeMailer()
    notifier = Notifier(events=events, mailer=mailer, frontend_url="https://a")
    on, off = user(), user(active=False)
    mention = note(on.id, document_name="D", actor={"name": "A"})
    quiet = note(off.id, document_name="D", actor={"name": "A"})
    failed = note(on.id, "document.failed")
    await notifier.deliver([mention, quiet, failed], {on.id: on, off.id: off})
    assert [c for c, _, _ in events.sent] == [f"user:{on.id}", f"user:{off.id}", f"user:{on.id}"]
    assert events.sent[0][2]["read_at"] is None
    assert [m.to for m in mailer.sent] == ["u@example.com"]


async def test_notifier_never_fails_after_commit() -> None:
    events = FakeEvents()
    notifier = Notifier(events=events, mailer=BrokenMailer(), frontend_url="https://a")
    target = user()
    await notifier.deliver([note(target.id, document_name="D")], {target.id: target})
    assert events.types() == ["notification.new"]
