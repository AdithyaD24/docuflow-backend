"""Page-range parsing. Pure (no PDF libraries), so the API process can validate requests."""

from __future__ import annotations

import re
from collections.abc import Sequence

_RANGE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+)\s*)?$")


def parse_ranges(text: str, page_count: int) -> list[int]:
    """'1-3, 5' (1-based, inclusive) → [0, 1, 2, 4]. Order kept, duplicates allowed."""
    out: list[int] = []
    for part in text.split(","):
        m = _RANGE.match(part)
        if not m:
            raise ValueError(f"'{part.strip()}' is not a page or a range like 2-5")
        start = int(m.group(1))
        end = int(m.group(2) or start)
        if start < 1 or end > page_count or start > end:
            raise ValueError(f"'{part.strip()}' is outside pages 1-{page_count}")
        out.extend(range(start - 1, end))
    return out


def split_groups(
    page_count: int, *, ranges: Sequence[str] | None, every_n: int | None
) -> list[list[int]]:
    if ranges:
        return [parse_ranges(r, page_count) for r in ranges]
    if every_n and every_n > 0:
        return [list(range(i, min(i + every_n, page_count))) for i in range(0, page_count, every_n)]
    raise ValueError("Give either ranges or every_n")
