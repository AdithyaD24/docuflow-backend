"""Page operations on files (spec §7 "Page operations", Phase 6). Pure: paths in, paths out.

Indexes here are 0-based. Every operation that produces a new version of the same document
also returns a page mapping (old index → new index, or None if the page is gone), which the
worker uses to move annotations and comment threads onto the new version.
"""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pikepdf

from app.pdf.errors import PdfRejectedError
from app.pdf.ranges import parse_ranges, split_groups

__all__ = ["PageMap", "PageSpec", "parse_ranges", "split_groups"]

PageMap = dict[int, int | None]


@dataclass(frozen=True, slots=True)
class PageSpec:
    """One page of the output: which source page (0-based), plus extra clockwise rotation."""

    source: int
    rotate: int = 0


def _open(path: Path) -> pikepdf.Pdf:
    try:
        return pikepdf.open(path)
    except pikepdf.PasswordError as exc:
        raise PdfRejectedError("encrypted", "The PDF is password-protected") from exc
    except pikepdf.PdfError as exc:
        raise PdfRejectedError("invalid_pdf", "The PDF could not be read") from exc


def _save(pdf: pikepdf.Pdf, dst: Path) -> None:
    pdf.remove_unreferenced_resources()
    pdf.save(dst, compress_streams=True, object_stream_mode=pikepdf.ObjectStreamMode.generate)


def organize(src: Path, dst: Path, specs: Sequence[PageSpec]) -> PageMap:
    """Rotate, reorder and delete in one pass: the output is `specs`, in order. A source page
    may appear once at most; pages not listed are deleted."""
    with _open(src) as pdf:
        count = len(pdf.pages)
        _check_specs(specs, count)
        out = pikepdf.new()
        for spec in specs:
            out.pages.append(pdf.pages[spec.source])
            if spec.rotate % 360:
                out.pages[-1].rotate(spec.rotate % 360, relative=True)
        _save(out, dst)
    placed = {spec.source: i for i, spec in enumerate(specs)}
    return {i: placed.get(i) for i in range(count)}


def _check_specs(specs: Sequence[PageSpec], count: int) -> None:
    if not specs:
        raise PdfRejectedError("no_pages", "A document needs at least one page")
    seen: set[int] = set()
    for spec in specs:
        if not 0 <= spec.source < count or spec.source in seen:
            raise PdfRejectedError("invalid_pages", "Each page may appear once, within range")
        if spec.rotate % 90:
            raise PdfRejectedError("invalid_rotation", "Rotation must be a multiple of 90°")
        seen.add(spec.source)


def insert(
    src: Path, other: Path, dst: Path, *, after: int, pages: Sequence[int] | None
) -> PageMap:
    """Insert `other`'s pages (all, or `pages`) after page `after` of `src` (-1 = at the start)."""
    with _open(src) as pdf, _open(other) as add:
        count = len(pdf.pages)
        if not -1 <= after < count:
            raise PdfRejectedError("invalid_pages", "Insert position is outside the document")
        chosen = list(pages) if pages is not None else list(range(len(add.pages)))
        if not chosen or any(not 0 <= i < len(add.pages) for i in chosen):
            raise PdfRejectedError("invalid_pages", "Pages to insert are outside the source")
        out = pikepdf.new()
        for i in range(after + 1):
            out.pages.append(pdf.pages[i])
        for i in chosen:
            out.pages.append(add.pages[i])
        for i in range(after + 1, count):
            out.pages.append(pdf.pages[i])
        _save(out, dst)
    shift = len(chosen)
    return {i: (i if i <= after else i + shift) for i in range(count)}


def select(src: Path, dst: Path, pages: Sequence[int]) -> None:
    """A new file with these pages (extract, split)."""
    with _open(src) as pdf:
        if not pages or any(not 0 <= i < len(pdf.pages) for i in pages):
            raise PdfRejectedError("invalid_pages", "Pages are outside the document")
        out = pikepdf.new()
        for i in pages:
            out.pages.append(pdf.pages[i])
        _save(out, dst)


def merge(parts: Sequence[tuple[Path, Sequence[int] | None]], dst: Path) -> None:
    """Concatenate files (each whole, or the listed pages) into one."""
    out = pikepdf.new()
    opened: list[pikepdf.Pdf] = []
    try:
        for path, pages in parts:
            pdf = _open(path)
            opened.append(pdf)
            chosen = list(pages) if pages is not None else list(range(len(pdf.pages)))
            if any(not 0 <= i < len(pdf.pages) for i in chosen):
                raise PdfRejectedError("invalid_pages", "Pages are outside a source document")
            for i in chosen:
                out.pages.append(pdf.pages[i])
        if not len(out.pages):
            raise PdfRejectedError("no_pages", "Nothing to merge")
        _save(out, dst)
    finally:
        for pdf in opened:
            pdf.close()


def compress(src: Path, dst: Path, *, image_dpi: int = 150, jpeg_quality: int = 75) -> None:
    """Downsample large images, recompress, dedupe and pack objects. Page geometry is untouched,
    so annotations keep their positions."""
    import pymupdf  # noqa: PLC0415 — heavy; worker only

    doc = pymupdf.open(src)
    try:
        # Images that can't be rewritten stay as they are.
        with contextlib.suppress(Exception):
            doc.rewrite_images(
                dpi_threshold=image_dpi + 50, dpi_target=image_dpi, quality=jpeg_quality
            )
        doc.save(dst, garbage=4, deflate=True, deflate_images=True, deflate_fonts=True, clean=True)
    finally:
        doc.close()
