"""Validate, sanitize and optimize an uploaded PDF for web viewing (spec §8, §11). Worker-only.

* Rejects non-PDFs (magic bytes), password-protected files and PDF bombs (page/object limits).
* Strips active content: document/page/annotation JavaScript, Launch/ImportData/RichMedia
  actions, open actions, additional-actions (/AA) and XFA forms. Embedded files are kept but
  flagged.
* Removes owner-password encryption, repairs what qpdf can, and packs objects into compressed
  object streams so PDF.js shows page 1 after a few range requests. Measured to beat
  linearization with PDF.js (DECISIONS D-039).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pikepdf
from pikepdf import Array, Dictionary, Name

from app.pdf.errors import PdfRejectedError

PDF_MAGIC = b"%PDF-"
MAGIC_SEARCH_BYTES = 1024  # the header may be preceded by junk; Acrobat accepts the first 1 KB
DANGEROUS_ACTIONS = frozenset(
    {"/JavaScript", "/Launch", "/ImportData", "/RichMediaExecute", "/Rendition", "/GoToE"}
)


@dataclass(frozen=True, slots=True)
class SanitizeLimits:
    max_pages: int = 5_000
    max_objects: int = 2_000_000


@dataclass(slots=True)
class SanitizeReport:
    page_count: int = 0
    removed_actions: int = 0
    removed_javascript_names: bool = False
    removed_xfa: bool = False
    had_owner_password: bool = False
    has_embedded_files: bool = False
    repaired: bool = False
    warnings: list[str] = field(default_factory=list)


def has_pdf_magic(head: bytes) -> bool:
    return PDF_MAGIC in head[:MAGIC_SEARCH_BYTES]


def sanitize_pdf(src: Path, dst: Path, *, limits: SanitizeLimits | None = None) -> SanitizeReport:
    limits = limits or SanitizeLimits()
    with src.open("rb") as fh:
        if not has_pdf_magic(fh.read(MAGIC_SEARCH_BYTES)):
            raise PdfRejectedError("not_a_pdf", "The file is not a PDF")

    try:
        pdf = pikepdf.open(src)
    except pikepdf.PasswordError as exc:
        raise PdfRejectedError(
            "encrypted", "The PDF is password-protected; remove the password and upload again"
        ) from exc
    except pikepdf.PdfError as exc:
        raise PdfRejectedError("corrupt", "The PDF is damaged and can't be repaired") from exc

    report = SanitizeReport()
    with pdf:
        report.warnings = [str(w) for w in pdf.get_warnings()][:20]
        report.repaired = bool(report.warnings)
        report.had_owner_password = pdf.is_encrypted

        if len(pdf.objects) > limits.max_objects:
            raise PdfRejectedError("too_complex", "The PDF has too many objects to process")
        try:
            report.page_count = len(pdf.pages)
        except pikepdf.PdfError as exc:
            raise PdfRejectedError("corrupt", "The PDF page tree is damaged") from exc
        if report.page_count == 0:
            raise PdfRejectedError("empty", "The PDF has no pages")
        if report.page_count > limits.max_pages:
            raise PdfRejectedError(
                "too_many_pages", f"PDFs are limited to {limits.max_pages} pages"
            )

        _strip_active_content(pdf, report)
        pdf.save(
            dst,
            # PDF.js resolves a document only after reading the last page's dictionary, which
            # walks every page dictionary. Object streams pack them near the start of the file
            # (a few range requests); linearization scatters them across it (D-039).
            object_stream_mode=pikepdf.ObjectStreamMode.generate,
            encryption=False,  # drop owner-password restrictions
            compress_streams=True,
            fix_metadata_version=True,
        )
    return report


def _strip_active_content(pdf: pikepdf.Pdf, report: SanitizeReport) -> None:
    root = pdf.Root
    for key in ("/OpenAction", "/AA"):
        if key in root:
            del root[key]
            report.removed_actions += 1

    names = root.get("/Names")
    if isinstance(names, Dictionary):
        if "/JavaScript" in names:
            del names["/JavaScript"]
            report.removed_javascript_names = True
        if "/EmbeddedFiles" in names:
            report.has_embedded_files = True

    acroform = root.get("/AcroForm")
    if isinstance(acroform, Dictionary) and "/XFA" in acroform:
        del acroform["/XFA"]  # scriptable XML forms; the AcroForm fields remain
        report.removed_xfa = True

    seen: set[tuple[int, int]] = set()
    for obj in pdf.objects:
        _scrub(obj, report, seen)


def _is_dangerous_action(value: object) -> bool:
    if not isinstance(value, Dictionary):
        return False
    kind = value.get("/S")
    return (isinstance(kind, Name) and str(kind) in DANGEROUS_ACTIONS) or "/JS" in value


def _scrub(obj: object, report: SanitizeReport, seen: set[tuple[int, int]]) -> None:
    """Depth-first over dictionaries/arrays, removing dangerous actions wherever they hang."""
    if isinstance(obj, (Dictionary, pikepdf.Stream)):
        if obj.is_indirect:
            ref = (obj.objgen[0], obj.objgen[1])
            if ref in seen:
                return
            seen.add(ref)
        if "/AA" in obj:
            del obj["/AA"]
            report.removed_actions += 1
        if "/A" in obj and _is_dangerous_action(obj["/A"]):
            del obj["/A"]
            report.removed_actions += 1
        if "/Next" in obj and _is_dangerous_action(obj["/Next"]):
            del obj["/Next"]
            report.removed_actions += 1
        if obj.get("/Subtype") == Name.FileAttachment:
            report.has_embedded_files = True
        for key in list(obj.keys()):
            child = obj.get(key)
            if isinstance(child, (Dictionary, Array, pikepdf.Stream)) and not (
                isinstance(child, (Dictionary, pikepdf.Stream))
                and child.is_indirect
                and key == "/Parent"
            ):
                _scrub(child, report, seen)
    elif isinstance(obj, Array):
        for item in obj:
            if isinstance(item, (Dictionary, Array, pikepdf.Stream)):
                _scrub(item, report, seen)
