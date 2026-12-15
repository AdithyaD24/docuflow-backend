"""Build test PDFs on the fly (no binary fixtures in git)."""

from __future__ import annotations

import re
from pathlib import Path

import pikepdf
import pymupdf
from pikepdf import Array, Dictionary, Name, String


def text_pdf(path: Path, pages: int = 3, *, rotate_last: int = 0) -> Path:
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page(width=612, height=792)  # US Letter
        page.insert_text((72, 72), f"Page {i + 1}: quarterly invoice total for DocuFlow testing.")
    if rotate_last:
        doc[-1].set_rotation(rotate_last)
    doc.save(path)
    doc.close()
    return path


def pages_pdf(path: Path, pages: list[list[str]]) -> Path:
    """One page per entry, one text line per string (for AI retrieval and PII tests)."""
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page(width=612, height=792)
        for n, line in enumerate(lines):
            page.insert_text((72, 72 + 18 * n), line, fontsize=11)
    doc.save(path)
    doc.close()
    return path


def image_only_pdf(path: Path, pages: int = 2) -> Path:
    """Looks like a scan: a raster image per page and no text layer."""
    doc = pymupdf.open()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 50, 50), False)
    pix.clear_with(200)
    for _ in range(pages):
        page = doc.new_page()
        page.insert_image(page.rect, pixmap=pix)
    doc.save(path)
    doc.close()
    return path


def scanned_text_pdf(path: Path, words: str = "Quarterly invoice from Zanzibar Logistics") -> Path:
    """A real-looking scan: text rendered to a 200 dpi raster, no text layer (OCR can read it)."""
    source = pymupdf.open()
    page = source.new_page(width=612, height=792)
    page.insert_text((72, 120), words, fontsize=24)
    pix = page.get_pixmap(dpi=200, alpha=False)
    source.close()
    doc = pymupdf.open()
    out = doc.new_page(width=612, height=792)
    out.insert_image(out.rect, pixmap=pix)
    doc.save(path)
    doc.close()
    return path


def form_pdf(path: Path, *, rotate: int = 0) -> Path:
    """An AcroForm: text, multiline text, checkbox, choice and a read-only text field."""
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 60), "Application form")
    specs: list[tuple[str, int, tuple[float, float, float, float], dict[str, object]]] = [
        ("full_name", pymupdf.PDF_WIDGET_TYPE_TEXT, (72, 80, 300, 100), {"text_maxlen": 40}),
        (
            "notes",
            pymupdf.PDF_WIDGET_TYPE_TEXT,
            (72, 110, 300, 160),
            {"field_flags": pymupdf.PDF_TX_FIELD_IS_MULTILINE},
        ),
        ("agree", pymupdf.PDF_WIDGET_TYPE_CHECKBOX, (72, 170, 86, 184), {}),
        (
            "country",
            pymupdf.PDF_WIDGET_TYPE_COMBOBOX,
            (72, 190, 220, 210),
            {"choice_values": ["India", "France", "Peru"], "field_value": "India"},
        ),
        (
            "reference",
            pymupdf.PDF_WIDGET_TYPE_TEXT,
            (72, 220, 220, 240),
            {"field_value": "REF-7", "field_flags": pymupdf.PDF_FIELD_IS_READ_ONLY},
        ),
    ]
    for name, kind, rect, extra in specs:
        w = pymupdf.Widget()
        w.field_name = name
        w.field_type = kind
        w.rect = pymupdf.Rect(rect)
        for key, value in extra.items():
            setattr(w, key, value)
        page.add_widget(w)
    if rotate:
        page.set_rotation(rotate)
    doc.save(path)
    doc.close()
    return path


def malicious_pdf(path: Path) -> Path:
    """Open-action JS, document-level JS, a page /AA, a Launch link and XFA."""
    text_pdf(path, pages=2)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        js = Dictionary(S=Name.JavaScript, JS=String("app.alert('pwned')"))
        pdf.Root.OpenAction = pdf.make_indirect(js)
        pdf.Root.Names = Dictionary(
            JavaScript=Dictionary(Names=Array([String("x"), pdf.make_indirect(js)]))
        )
        pdf.Root.AcroForm = Dictionary(Fields=Array([]), XFA=String("<xdp/>"))
        page = pdf.pages[0]
        page.obj.AA = Dictionary(O=Dictionary(S=Name.JavaScript, JS=String("1")))
        launch = Dictionary(S=Name.Launch, F=String("calc.exe"))
        link = Dictionary(
            Type=Name.Annot,
            Subtype=Name.Link,
            Rect=Array([0, 0, 100, 100]),
            A=launch,
        )
        page.obj.Annots = pdf.make_indirect(Array([pdf.make_indirect(link)]))
        pdf.save(path)
    return path


def encrypted_pdf(path: Path, *, user_password: str = "secret") -> Path:
    text_pdf(path, pages=1)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.save(path, encryption=pikepdf.Encryption(user=user_password, owner="owner-pass"))
    return path


def owner_locked_pdf(path: Path) -> Path:
    """Opens without a password but carries owner restrictions."""
    return encrypted_pdf(path, user_password="")


def contains(path: Path, needle: bytes) -> bool:
    """True if `needle` appears in any decompressed object of the PDF."""
    with pikepdf.open(path) as pdf:
        for obj in pdf.objects:
            if isinstance(obj, pikepdf.Stream):
                if needle in obj.read_bytes():
                    return True
            elif needle in bytes(repr(obj), "utf-8", "replace"):
                return True
    return False


def assert_viewer_optimized(path: Path) -> None:
    """Page dictionaries live in compressed object streams, not as plain objects (D-039)."""
    raw = path.read_bytes()
    assert b"/ObjStm" in raw
    assert re.search(rb"/Type\s*/Page\b", raw) is None
    with pikepdf.open(path) as pdf:
        assert not pdf.is_linearized
