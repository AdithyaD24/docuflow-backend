"""Find text on PDF pages and return where it sits, in annotation space (worker only).

Used to turn AI-detected PII ("jane@example.com on page 2") into redaction rectangles. Rects
come back in PDF user space (points, origin bottom-left, unrotated) like every annotation
(backend D-041): MuPDF's own coordinates are mapped through the inverse page matrix.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pymupdf

from app.pdf.errors import PdfRejectedError

Rect = list[float]
MAX_HITS = 50  # per phrase and page


def _to_pdf(page: pymupdf.Page, r: pymupdf.Rect) -> Rect:
    box = (r * ~page.transformation_matrix).normalize()
    return [round(box.x0, 2), round(box.y0, 2), round(box.x1, 2), round(box.y1, 2)]


def locate(path: Path, wanted: Mapping[int, Sequence[str]]) -> dict[tuple[int, str], list[Rect]]:
    """{(page index, phrase): [rect, …]} for every phrase found (case-insensitive)."""
    try:
        doc = pymupdf.open(path)
    except Exception as exc:
        raise PdfRejectedError("invalid_pdf", "The PDF could not be read") from exc
    found: dict[tuple[int, str], list[Rect]] = {}
    try:
        for index, phrases in wanted.items():
            if not 0 <= index < doc.page_count:
                continue
            page = doc[index]
            for phrase in dict.fromkeys(p.strip() for p in phrases):
                if not phrase:
                    continue
                hits = page.search_for(phrase)[:MAX_HITS]
                if hits:
                    found[(index, phrase)] = [_to_pdf(page, h) for h in hits]
    finally:
        doc.close()
    return found
