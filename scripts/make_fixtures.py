"""Regenerate the sample PDFs in tests/fixtures/pdfs (spec §15).

Run `uv run python scripts/make_fixtures.py`.

Deterministic and small enough to commit. Used by `make seed` and handy for manual testing:
small, 300 pages, scanned (image only, no text layer), encrypted, malformed, and with forms.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf as fitz

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "pdfs"
LOREM = (
    "DocuFlow sample document. Lorem ipsum dolor sit amet, consectetur adipiscing elit, "
    "sed do eiusmod tempor incididunt ut labore et dolore magna aliqua."
)


def _text_page(doc: fitz.Document, n: int, title: str) -> None:
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 90), f"{title} — page {n}", fontsize=22)
    y = 140.0
    for i in range(18):
        page.insert_text((72, y), f"{i + 1:02d}. {LOREM[: 70 + (i * 7) % 40]}", fontsize=11)
        y += 30


def small() -> None:
    doc = fitz.open()
    for n in range(1, 4):
        _text_page(doc, n, "Service agreement")
    doc.save(OUT / "small.pdf", garbage=4, deflate=True)


def long() -> None:
    doc = fitz.open()
    for n in range(1, 301):
        _text_page(doc, n, "Annual report")
        if n % 50 == 0:
            doc[-1].set_rotation(90)
    doc.save(OUT / "long-300-pages.pdf", garbage=4, deflate=True)


def scanned() -> None:
    """Pages that are only pictures of text: what OCR (Phase 8) is for."""
    src = fitz.open()
    _text_page(src, 1, "Scanned invoice")
    pix = src[0].get_pixmap(dpi=80, colorspace=fitz.csGRAY)
    doc = fitz.open()
    for _ in range(2):
        page = doc.new_page(width=612, height=792)
        page.insert_image(page.rect, pixmap=pix)
    doc.save(OUT / "scanned.pdf", garbage=4, deflate=True)


def forms() -> None:
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 90), "Application form", fontsize=22)
    for i, (label, kind) in enumerate(
        [
            ("Full name", fitz.PDF_WIDGET_TYPE_TEXT),
            ("Email", fitz.PDF_WIDGET_TYPE_TEXT),
            ("I agree to the terms", fitz.PDF_WIDGET_TYPE_CHECKBOX),
        ]
    ):
        y = 150 + i * 50
        page.insert_text((72, y + 14), label, fontsize=12)
        w = fitz.Widget()
        w.field_name = label.lower().replace(" ", "_")
        w.field_type = kind
        width = 16 if kind == fitz.PDF_WIDGET_TYPE_CHECKBOX else 250
        w.rect = fitz.Rect(220, y, 220 + width, y + 20)
        page.add_widget(w)
    doc.save(OUT / "with-forms.pdf", garbage=4, deflate=True)


def encrypted() -> None:
    doc = fitz.open()
    _text_page(doc, 1, "Confidential")
    doc.save(
        OUT / "encrypted-password-docuflow.pdf",
        encryption=fitz.PDF_ENCRYPT_AES_256,
        user_pw="docuflow",
        owner_pw="docuflow-owner",
    )


def malformed() -> None:
    data = (OUT / "small.pdf").read_bytes()
    (OUT / "malformed.pdf").write_bytes(data[: len(data) // 3])


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for make in (small, long, scanned, forms, encrypted, malformed):
        make()
    for f in sorted(OUT.glob("*.pdf")):
        print(f"{f.name:40} {f.stat().st_size:>9,} B")
