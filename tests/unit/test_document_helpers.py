from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.core.errors import BadRequestError, PreconditionFailedError, PreconditionRequiredError
from app.permissions import Level
from app.schemas.document import UploadCreate, permission_name
from app.schemas.pagination import decode_keyset, encode_keyset
from app.services.documents import MIN_PART_SIZE, download_name, parse_if_match, plan_parts

MB = 1024 * 1024


@pytest.mark.parametrize(
    ("size", "preferred", "expected"),
    [
        (60 * MB, 16 * MB, (16 * MB, 4)),
        (16 * MB, 16 * MB, (16 * MB, 1)),
        (200 * MB, 1 * MB, (MIN_PART_SIZE, 40)),  # S3's 5 MB minimum wins
        (100_000 * MB, 5 * MB, (10 * MB, 10_000)),  # 10 000-part cap wins
    ],
)
def test_plan_parts(size: int, preferred: int, expected: tuple[int, int]) -> None:
    part_size, count = plan_parts(size, preferred)
    assert (part_size, count) == expected
    assert part_size * count >= size
    assert count <= 10_000


@pytest.mark.parametrize(("header", "value"), [('"3"', 3), ("3", 3), ('W/"12"', 12)])
def test_parse_if_match(header: str, value: int) -> None:
    assert parse_if_match(header) == value


def test_if_match_missing_is_428() -> None:
    with pytest.raises(PreconditionRequiredError):
        parse_if_match(None)


def test_if_match_garbage_is_412() -> None:
    with pytest.raises(PreconditionFailedError):
        parse_if_match('"abc"')


@pytest.mark.parametrize(
    ("name", "expected"), [("Contract", "Contract.pdf"), ("a.PDF", "a.PDF"), ("x.pdf", "x.pdf")]
)
def test_download_name(name: str, expected: str) -> None:
    assert download_name(name) == expected


@pytest.mark.parametrize(
    ("level", "name"),
    [
        (Level.VIEWER, "viewer"),
        (Level.COMMENTER, "commenter"),
        (Level.EDITOR, "editor"),
        (Level.OWNER, "owner"),
    ],
)
def test_permission_name(level: Level, name: str) -> None:
    assert permission_name(level) == name


def test_keyset_cursor_roundtrip() -> None:
    ts, ident = datetime(2026, 12, 11, 10, 0, tzinfo=UTC), uuid.uuid4()
    values = decode_keyset(encode_keyset([ts, ident]), size=2)
    assert values == [ts.isoformat(), str(ident)]


@pytest.mark.parametrize("cursor", ["!!!", "W10", "WyJhIl0"])  # garbage, [], ["a"]
def test_keyset_cursor_rejects_garbage(cursor: str) -> None:
    with pytest.raises(BadRequestError):
        decode_keyset(cursor, size=2)


@pytest.mark.parametrize("name", ["../../etc/passwd", "a/b.pdf", "x\x00.pdf", "tab\there"])
def test_upload_names_reject_path_and_control_chars(name: str) -> None:
    with pytest.raises(ValidationError):
        UploadCreate(workspace_id=uuid.uuid4(), name=name, size_bytes=10)


def test_upload_size_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        UploadCreate(workspace_id=uuid.uuid4(), name="a.pdf", size_bytes=0)
