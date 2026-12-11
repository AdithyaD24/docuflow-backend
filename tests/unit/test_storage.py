from __future__ import annotations

import uuid
from urllib.parse import parse_qs, urlparse

import pytest

from app.storage import keys, s3

WS = uuid.UUID("00000000-0000-7000-8000-000000000001")
DOC = uuid.UUID("00000000-0000-7000-8000-000000000002")


def test_version_key_layout() -> None:
    k = keys.version_key(WS, DOC, 3)
    assert k.startswith(f"ws/{WS}/docs/{DOC}/v/3/")
    assert k.endswith(".pdf")


def test_version_key_rejects_zero() -> None:
    with pytest.raises(ValueError, match="version_number"):
        keys.version_key(WS, DOC, 0)


def test_version_keys_are_unique_unless_pinned() -> None:
    assert keys.version_key(WS, DOC, 1) != keys.version_key(WS, DOC, 1)
    job = uuid.UUID("00000000-0000-7000-8000-0000000000aa")
    assert keys.version_key(WS, DOC, 1, job) == keys.version_key(WS, DOC, 1, job)


def test_upload_key_is_deterministic() -> None:
    assert keys.upload_key(WS, DOC) == f"ws/{WS}/uploads/{DOC}/original.pdf"


def test_thumbnail_key_is_deterministic() -> None:
    assert keys.thumbnail_key(WS, DOC, 1, 0) == f"ws/{WS}/docs/{DOC}/v/1/thumbs/0.png"


@pytest.mark.parametrize(
    ("name", "ascii_part"),
    [
        ("report.pdf", 'filename="report.pdf"'),
        ('evil"name.pdf', 'filename="evilname.pdf"'),
        ("Résumé.pdf", 'filename="Rsum.pdf"'),
        ("契約.pdf", 'filename=".pdf"'),
    ],
)
def test_content_disposition(name: str, ascii_part: str) -> None:
    header = s3.content_disposition(name)
    assert header.startswith("attachment; ")
    assert ascii_part in header
    assert "filename*=UTF-8''" in header


def test_presign_get_is_short_lived_and_sets_disposition() -> None:
    url = s3.presign_get("ws/x/docs/y/v/1/z.pdf", download_name="a.pdf")
    q = parse_qs(urlparse(url).query)
    assert q["X-Amz-Expires"] == ["300"]
    assert "attachment" in q["response-content-disposition"][0]
