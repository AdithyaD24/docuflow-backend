"""Page geometry, text and thumbnails with PyMuPDF (spec §8). Worker-only."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pymupdf

THUMBNAIL_WIDTH_PX = 200
# Below this many extractable characters per page on average, treat the document as scanned
# (images of text) and queue OCR (Phase 8).
SCANNED_CHARS_PER_PAGE = 25


@dataclass(frozen=True, slots=True)
class PageInfo:
    index: int
    width_pt: float  # unrotated CropBox, PDF points
    height_pt: float
    rotation: int  # /Rotate, one of 0/90/180/270
    text: str


@dataclass(frozen=True, slots=True)
class ExtractResult:
    pages: list[PageInfo]

    @property
    def is_scanned(self) -> bool:
        if not self.pages:
            return False
        total = sum(len(p.text.strip()) for p in self.pages)
        return total / len(self.pages) < SCANNED_CHARS_PER_PAGE


def extract_pages(path: Path) -> ExtractResult:
    pages: list[PageInfo] = []
    with pymupdf.open(path) as doc:
        for page in doc:
            box = page.cropbox  # unrotated; the viewer applies `rotation`
            pages.append(
                PageInfo(
                    index=page.number or 0,
                    width_pt=round(float(box.width), 3),
                    height_pt=round(float(box.height), 3),
                    rotation=int(page.rotation) % 360,
                    text=_clean(page.get_text("text", sort=True)),
                )
            )
    return ExtractResult(pages)


def render_thumbnails(
    path: Path, *, width_px: int = THUMBNAIL_WIDTH_PX
) -> Iterator[tuple[int, bytes]]:
    """Yield `(page_index, png_bytes)` in page order, page 1 first (spec §8)."""
    with pymupdf.open(path) as doc:
        for page in doc:
            rect = page.rect  # rotated, as displayed
            zoom = width_px / rect.width if rect.width else 1.0
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            yield page.number or 0, pix.tobytes("png")


def _clean(text: str) -> str:
    # Postgres text can't hold NUL; FTS doesn't need form feeds.
    return text.replace("\x00", "").replace("\x0c", "\n").strip()
