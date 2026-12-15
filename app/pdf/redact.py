"""Permanent redaction and password protection (spec §11, Phase 7).

Redaction really removes content: MuPDF's `apply_redactions` deletes the text glyphs under each
area from the content stream, blanks the covered image pixels and drops covered vector graphics,
then paints a black box. Afterwards the file is rewritten with `garbage=4` (unreferenced
objects, including the old content streams, are dropped), and metadata and annotations that
could repeat the text are removed. Geometry arrives in PDF user space (points, origin
bottom-left, unrotated), like every annotation (backend D-041).
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping, Sequence
from pathlib import Path

import pikepdf
import pymupdf

from app.pdf.errors import PdfRejectedError

Rect = Sequence[float]


def _to_mupdf(page: pymupdf.Page, r: Rect) -> pymupdf.Rect:
    m = page.transformation_matrix
    rect: pymupdf.Rect = pymupdf.Rect(
        pymupdf.Point(r[0], r[1]) * m, pymupdf.Point(r[2], r[3]) * m
    ).normalize()
    return rect


def redact(src: Path, dst: Path, areas: Mapping[int, Sequence[Rect]]) -> int:
    """Remove everything under `areas` ({page index: [rects]}). Returns the areas applied."""
    try:
        doc = pymupdf.open(src)
    except Exception as exc:
        raise PdfRejectedError("invalid_pdf", "The PDF could not be read") from exc
    applied = 0
    try:
        for index, rects in areas.items():
            if not 0 <= index < doc.page_count or not rects:
                continue
            page = doc[index]
            for r in rects:
                box = _to_mupdf(page, r)
                if box.is_empty:
                    continue
                page.add_redact_annot(box, fill=(0, 0, 0))
                applied += 1
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_PIXELS,
                graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
            )
        # Existing annotations, form values and metadata may quote the removed text.
        for i in range(doc.page_count):
            page = doc[i]
            for annot in list(page.annots() or []):
                page.delete_annot(annot)
        doc.set_metadata({})
        doc.del_xml_metadata()
        doc.save(dst, garbage=4, deflate=True, clean=True)
    finally:
        doc.close()
    return applied


def encrypt(src: Path, dst: Path, password: str) -> None:
    """AES-256 (PDF 2.0, R6) with `password` to open; the owner password is random, so the
    permissions can't be lifted by anyone who only knows the open password."""
    with pikepdf.open(src) as pdf:
        pdf.save(
            dst,
            encryption=pikepdf.Encryption(
                user=password, owner=secrets.token_urlsafe(32), R=6, aes=True
            ),
        )
