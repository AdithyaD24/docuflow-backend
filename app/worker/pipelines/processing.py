"""Pure, file-level part of ingest: magic check → malware scan → sanitize/linearize → extract.

No database or object storage here, so it's unit-testable with real PDFs and a fake scanner.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.db.uuid7 import uuid7
from app.models.form import FormField
from app.pdf.errors import PdfRejectedError
from app.pdf.extract import ExtractResult, extract_pages
from app.pdf.forms import FieldInfo, read_fields
from app.pdf.sanitize import (
    MAGIC_SEARCH_BYTES,
    SanitizeLimits,
    SanitizeReport,
    has_pdf_magic,
    sanitize_pdf,
)
from app.scanning.clamav import Scanner


@dataclass(frozen=True, slots=True)
class Infected:
    signature: str


@dataclass(frozen=True, slots=True)
class Processed:
    path: Path  # sanitized + linearized file
    sha256: str
    size_bytes: int
    report: SanitizeReport
    extract: ExtractResult
    fields: list[FieldInfo]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def check_magic(path: Path) -> None:
    with path.open("rb") as fh:
        if not has_pdf_magic(fh.read(MAGIC_SEARCH_BYTES)):
            raise PdfRejectedError("not_a_pdf", "The file is not a PDF")


def scan(path: Path, scanner: Scanner | None) -> Infected | None:
    """`scanner=None` only when CLAMAV_ENABLED=false (local/test; refused in prod)."""
    if scanner is None:
        return None
    result = scanner.scan_file(path)
    return None if result.clean else Infected(result.signature or "unknown")


def sanitize_and_extract(src: Path, workdir: Path, *, limits: SanitizeLimits) -> Processed:
    out = workdir / "sanitized.pdf"
    report = sanitize_pdf(src, out, limits=limits)
    return Processed(
        path=out,
        sha256=sha256_file(out),
        size_bytes=out.stat().st_size,
        report=report,
        extract=extract_pages(out),
        fields=read_fields(out),
    )


def form_field_rows(version_id: uuid.UUID, fields: list[FieldInfo]) -> list[FormField]:
    """ORM rows for a version's AcroForm widgets (added by the caller's session)."""
    return [
        FormField(
            id=uuid7(),
            version_id=version_id,
            page_index=f.page_index,
            name=f.name,
            field_type=f.type,
            rect=list(f.rect),
            options=list(f.options),
            export_value=f.export_value,
            default_value=f.value,
            read_only=f.read_only,
            required=f.required,
            multiline=f.multiline,
            max_length=f.max_length,
        )
        for f in fields
    ]
