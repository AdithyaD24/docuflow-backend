"""@mentions in comment bodies.

The SPA inserts a mention as `@[Display Name](user:<uuid>)`, so a mention names a user by id
and renaming someone never breaks it. The service keeps only ids of people who can read the
document; other tokens stay in the text and render as plain text.
"""

from __future__ import annotations

import re
import uuid

MAX_MENTIONS = 20
MENTION_RE = re.compile(
    r"@\[(?P<name>[^\]\n]{1,200})\]\(user:(?P<id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\)"
)


def parse_mentions(body: str) -> list[uuid.UUID]:
    """Unique mentioned user ids in order of first appearance (at most MAX_MENTIONS)."""
    seen: dict[uuid.UUID, None] = {}
    for match in MENTION_RE.finditer(body):
        seen.setdefault(uuid.UUID(match["id"]), None)
        if len(seen) == MAX_MENTIONS:
            break
    return list(seen)


def plain_text(body: str) -> str:
    """The body with mention tokens shown as `@Name` (for notifications and exports)."""
    return MENTION_RE.sub(lambda m: f"@{m['name']}", body)


def excerpt(body: str, limit: int = 140) -> str:
    text = " ".join(plain_text(body).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
