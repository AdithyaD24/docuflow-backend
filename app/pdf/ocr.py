"""OCR with ocrmypdf + Tesseract (spec §3, §8; Phase 8). Worker-only, `ocr` queue.

The result is the same pages with an invisible text layer added where a page has no text, so
it becomes searchable and selectable without changing how it looks. Pages that already carry
text are left alone (`mode="skip"`), so mixed documents are safe. Output is a plain PDF (not
PDF/A): conversion to PDF/A rewrites fonts and colour spaces and can change the look.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from app.pdf.errors import PdfRejectedError

# Tesseract language codes ("eng", "deu", "chi_sim"), joined with "+".
LANGUAGE_RE = re.compile(r"^[a-z]{3}(_[a-z]{3,4})?(\+[a-z]{3}(_[a-z]{3,4})?){0,4}$")


class OcrUnavailableError(PdfRejectedError):
    def __init__(self, detail: str) -> None:
        super().__init__("ocr_unavailable", detail)


def available() -> bool:
    """Tesseract is on PATH (the worker image installs it; dev machines may not)."""
    return shutil.which("tesseract") is not None


def ocr(src: Path, dst: Path, *, language: str = "eng", jobs: int = 1) -> None:
    if not LANGUAGE_RE.fullmatch(language):
        raise PdfRejectedError("invalid_language", "Unsupported OCR language")
    if not available():
        raise OcrUnavailableError("Text recognition isn't installed on this server")
    import ocrmypdf  # noqa: PLC0415  (heavy import; only the OCR worker needs it)
    from ocrmypdf import exceptions as ocr_errors  # noqa: PLC0415

    try:
        ocrmypdf.ocr(
            src,
            dst,
            language=language,
            mode="skip",
            output_type="pdf",
            optimize=0,
            jobs=jobs,
            progress_bar=False,
            rotate_pages=False,
            deskew=False,
            tesseract_timeout=180,
            max_image_mpixels=250,
        )
    except ocr_errors.MissingDependencyError as exc:
        raise OcrUnavailableError(str(exc)[:200] or "OCR dependency missing") from exc
    except ocr_errors.EncryptedPdfError as exc:
        raise PdfRejectedError("encrypted", "Encrypted PDFs can't be processed") from exc
    except ocr_errors.InputFileError as exc:
        raise PdfRejectedError("invalid_pdf", "The PDF could not be read for OCR") from exc
    except ocr_errors.ExitCodeException as exc:
        raise PdfRejectedError("ocr_failed", "Text recognition failed") from exc
