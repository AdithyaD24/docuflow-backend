"""Opaque cursors for keyset pagination (spec §7: `?limit=&cursor=` → `{items, next_cursor}`)."""

from __future__ import annotations

import base64
import binascii
import uuid

from app.core.errors import BadRequestError

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


def encode_cursor(last_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(last_id.bytes).rstrip(b"=").decode()


def decode_cursor(cursor: str | None) -> uuid.UUID | None:
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        return uuid.UUID(bytes=raw)
    except (binascii.Error, ValueError) as exc:
        raise BadRequestError("Invalid pagination cursor", code="invalid_cursor") from exc
