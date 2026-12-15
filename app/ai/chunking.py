"""Page-aware chunking (spec §10: ~800 tokens, 100 overlap, page ranges kept).

Chunks never span pages (backend D-066): a citation to a chunk is then a citation to exactly
one page, which is what the viewer jumps to. Long pages split at whitespace with overlap;
token counts are estimated at ~4 characters per token, which is close enough for budgeting
(exact counts come back from the provider with each call).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass

CHARS_PER_TOKEN = 4
_SPACES = re.compile(r"[ \t\f\v]+")
_BLANK_LINES = re.compile(r"\n{3,}")


@dataclass(frozen=True, slots=True)
class Chunk:
    page_index: int  # 0-based, like document_pages
    chunk_index: int  # order within the version
    content: str
    token_count: int


def estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / CHARS_PER_TOKEN)) if text else 0


def normalize(text: str) -> str:
    text = _SPACES.sub(" ", text.replace("\r\n", "\n").replace("\r", "\n"))
    return _BLANK_LINES.sub("\n\n", text).strip()


def _cut(text: str, start: int, limit: int) -> int:
    """End of a piece starting at `start`: at most `limit` chars, ending at whitespace."""
    end = start + limit
    if end >= len(text):
        return len(text)
    space = max(text.rfind(" ", start + limit // 2, end), text.rfind("\n", start + limit // 2, end))
    return space if space > start else end


def _split(text: str, limit: int, overlap: int) -> list[str]:
    pieces: list[str] = []
    start = 0
    while start < len(text):
        end = _cut(text, start, limit)
        pieces.append(text[start:end].strip())
        if end >= len(text):
            break
        nxt = max(end - overlap, start + 1)
        space = text.find(" ", nxt, end)  # start the overlap on a word boundary
        start = space + 1 if space != -1 else nxt
    return [p for p in pieces if p]


def chunk_pages(
    pages: Iterable[tuple[int, str | None]], *, max_tokens: int = 800, overlap_tokens: int = 100
) -> list[Chunk]:
    limit = max_tokens * CHARS_PER_TOKEN
    overlap = min(overlap_tokens, max_tokens // 2) * CHARS_PER_TOKEN
    chunks: list[Chunk] = []
    for page_index, raw in pages:
        text = normalize(raw or "")
        for piece in _split(text, limit, overlap):
            chunks.append(Chunk(page_index, len(chunks), piece, estimate_tokens(piece)))
    return chunks
