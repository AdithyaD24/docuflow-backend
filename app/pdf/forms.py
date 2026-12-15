"""AcroForm fields with PyMuPDF (spec §16 Phase 8). Worker-only.

`read_fields` lists every widget of a file (one entry per widget: a radio group has several
entries sharing a name). Rects are returned in PDF user space (points, origin bottom-left,
unrotated), like annotation geometry (D-041), so the viewer places inputs with the same math.

`fill_fields` writes values into a document that is open for export. Values are validated by
the API against the fields stored for the version; here they are applied defensively anyway
(unknown names, wrong types and read-only fields are skipped and counted).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pymupdf

FieldValue = str | bool

_TYPES: dict[int, str] = {
    pymupdf.PDF_WIDGET_TYPE_TEXT: "text",
    pymupdf.PDF_WIDGET_TYPE_CHECKBOX: "checkbox",
    pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON: "radio",
    pymupdf.PDF_WIDGET_TYPE_COMBOBOX: "choice",
    pymupdf.PDF_WIDGET_TYPE_LISTBOX: "choice",
    pymupdf.PDF_WIDGET_TYPE_SIGNATURE: "signature",
}
MAX_FIELDS = 2000
MAX_TEXT = 10_000


@dataclass(frozen=True, slots=True)
class FieldInfo:
    name: str
    type: str  # text | checkbox | radio | choice | signature
    page_index: int
    rect: tuple[float, float, float, float]  # PDF user space
    options: tuple[str, ...]  # choice options
    export_value: str | None  # checkbox / radio "on" state
    value: FieldValue | None  # current value in the file
    read_only: bool
    required: bool
    multiline: bool
    max_length: int | None


def _pdf_rect(page: pymupdf.Page, rect: pymupdf.Rect) -> tuple[float, float, float, float]:
    inv = ~page.transformation_matrix
    p0 = pymupdf.Point(rect.x0, rect.y0) * inv
    p1 = pymupdf.Point(rect.x1, rect.y1) * inv
    r = pymupdf.Rect(p0, p1).normalize()
    return (round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2))


def _value(kind: str, widget: pymupdf.Widget, on: str | None) -> FieldValue | None:
    raw = widget.field_value
    if kind == "checkbox":
        return raw not in (None, "", "Off", False)
    if kind == "radio":
        return on if on is not None and raw == on else None
    if raw in (None, ""):
        return None
    return str(raw)


def read_fields(path: Path) -> list[FieldInfo]:
    fields: list[FieldInfo] = []
    with pymupdf.open(path) as doc:
        if not doc.is_form_pdf:
            return fields
        for index in range(doc.page_count):
            page = doc[index]  # keep the page alive while its widgets are read
            for widget in page.widgets() or []:
                kind = _TYPES.get(widget.field_type)
                name = (widget.field_name or "").strip()
                if kind is None or not name:
                    continue
                on: str | None = None
                if kind in ("checkbox", "radio"):
                    state = widget.on_state()
                    on = state if isinstance(state, str) and state != "Off" else None
                    if kind == "radio" and on is None:
                        continue  # a radio without an "on" appearance can't be selected
                flags = int(widget.field_flags or 0)
                max_len = int(widget.text_maxlen or 0)
                fields.append(
                    FieldInfo(
                        name=name[:255],
                        type=kind,
                        page_index=index,
                        rect=_pdf_rect(page, widget.rect),
                        options=tuple(str(o) for o in (widget.choice_values or ()) if o)[:500],
                        export_value=on,
                        value=_value(kind, widget, on),
                        read_only=bool(flags & pymupdf.PDF_FIELD_IS_READ_ONLY),
                        required=bool(flags & pymupdf.PDF_FIELD_IS_REQUIRED),
                        multiline=kind == "text"
                        and bool(flags & pymupdf.PDF_TX_FIELD_IS_MULTILINE),
                        max_length=max_len or None,
                    )
                )
                if len(fields) >= MAX_FIELDS:
                    return fields
    return fields


def _apply(kind: str, widget: pymupdf.Widget, value: FieldValue) -> bool:
    if kind == "text" and isinstance(value, str):
        limit = int(widget.text_maxlen or 0) or MAX_TEXT
        widget.field_value = value[:limit]
        return True
    if kind == "checkbox" and isinstance(value, bool):
        state = widget.on_state()
        widget.field_value = (state if isinstance(state, str) else True) if value else "Off"
        return True
    if kind == "radio" and isinstance(value, str):
        state = widget.on_state()
        widget.field_value = state if state == value else "Off"
        return True
    if kind == "choice" and isinstance(value, str):
        if value and value not in (widget.choice_values or ()):
            return False
        widget.field_value = value
        return True
    return False


def fill_fields(doc: pymupdf.Document, values: Mapping[str, FieldValue]) -> tuple[int, int]:
    """Write `values` into the open document's widgets. Returns (filled, skipped) names."""
    if not values or not doc.is_form_pdf:
        return 0, len(values)
    filled: set[str] = set()
    for index in range(doc.page_count):
        page = doc[index]
        for widget in page.widgets() or []:
            name = (widget.field_name or "").strip()
            kind = _TYPES.get(widget.field_type)
            if name not in values or kind in (None, "signature"):
                continue
            if int(widget.field_flags or 0) & pymupdf.PDF_FIELD_IS_READ_ONLY:
                continue
            if _apply(kind or "", widget, values[name]):
                widget.update()
                filled.add(name)
    return len(filled), len(set(values) - filled)


def fill_file(src: Path, dst: Path, values: Mapping[str, FieldValue]) -> tuple[int, int]:
    with pymupdf.open(src) as doc:
        result = fill_fields(doc, values)
        doc.save(dst, garbage=3, deflate=True)
    return result


def field_names(fields: Sequence[FieldInfo]) -> set[str]:
    return {f.name for f in fields}
