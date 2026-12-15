"""Export with annotations (spec §7 `download?flatten=`, Phase 6 acceptance: "exported PDF opens
in Acrobat with annotations").

Our annotations become standard PDF annotation objects (Highlight, Ink, Square, FreeText…), so
any reader shows them and lists them in its comments pane; their comment threads go into the
popup text. With `flatten=True` they are burned into the page content instead, so they can no
longer be edited or removed.

Geometry arrives in PDF user space (points, origin bottom-left, unrotated, backend D-041);
`page.transformation_matrix` maps it to MuPDF's top-left space, rotation and crop included.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pymupdf

from app.pdf.errors import PdfRejectedError
from app.pdf.forms import FieldValue, fill_fields


@dataclass(frozen=True, slots=True)
class ExportAnnotation:
    page_index: int
    type: str
    geometry: dict[str, Any]
    style: dict[str, Any]
    content: str | None
    author: str
    comments: Sequence[tuple[str, str]] = field(default_factory=tuple)  # (author, text)


@dataclass(frozen=True, slots=True)
class ExportReport:
    written: int
    skipped: int


def _rgb(hex_color: object, fallback: tuple[float, float, float]) -> tuple[float, float, float]:
    if isinstance(hex_color, str) and len(hex_color) == 7 and hex_color.startswith("#"):
        try:
            return tuple(int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5))  # type: ignore[return-value]
        except ValueError:
            return fallback
    return fallback


def _text(a: ExportAnnotation) -> str:
    parts = [a.content] if a.content else []
    parts += [f"{who}: {body}" for who, body in a.comments if body]
    return "\n\n".join(parts)


def _rect(page: pymupdf.Page, r: Sequence[float]) -> pymupdf.Rect:
    m = page.transformation_matrix
    p0 = pymupdf.Point(r[0], r[1]) * m
    p1 = pymupdf.Point(r[2], r[3]) * m
    rect: pymupdf.Rect = pymupdf.Rect(p0, p1).normalize()
    return rect


def _point(page: pymupdf.Page, p: Sequence[float]) -> pymupdf.Point:
    point: pymupdf.Point = pymupdf.Point(p[0], p[1]) * page.transformation_matrix
    return point


def _add(page: pymupdf.Page, a: ExportAnnotation) -> pymupdf.Annot | None:  # noqa: PLR0911, PLR0912
    g, s = a.geometry, a.style
    color = _rgb(s.get("color"), (1.0, 0.83, 0.0))
    kind = a.type
    if kind in ("highlight", "underline", "strikeout"):
        quads = [_rect(page, r).quad for r in g.get("rects", [])]
        if not quads:
            return None
        add = {
            "highlight": page.add_highlight_annot,
            "underline": page.add_underline_annot,
            "strikeout": page.add_strikeout_annot,
        }[kind]
        annot = add(quads=quads)
        annot.set_colors(stroke=color)
        return annot
    if kind == "redaction":
        # Marked, not applied: permanent redaction is its own operation (Phase 7).
        rects = [_rect(page, r) for r in g.get("rects", [])]
        if not rects:
            return None
        return page.add_redact_annot(rects[0], fill=(0, 0, 0))
    if kind == "note":
        box = _rect(page, g["rect"])
        annot = page.add_text_annot(box.tl, _text(a) or " ", icon="Note")
        annot.set_colors(stroke=color)
        return annot
    if kind == "freetext":
        size = float(s.get("font_size", 12))
        annot = page.add_freetext_annot(
            _rect(page, g["rect"]),
            a.content or "",
            fontsize=size,
            text_color=_rgb(s.get("color"), (0.0, 0.0, 0.0)),
        )
        return annot
    if kind == "ink":
        paths: list[list[tuple[float, float]]] = []
        for path in g.get("paths", []):
            pts = [_point(page, p) for p in path]
            if pts:
                paths.append([(float(pt.x), float(pt.y)) for pt in pts])
        if not paths:
            return None
        return page.add_ink_annot(paths)
    if kind in ("rectangle", "ellipse", "stamp"):
        box = _rect(page, g["rect"])
        annot = page.add_circle_annot(box) if kind == "ellipse" else page.add_rect_annot(box)
        fill = s.get("fill_color")
        annot.set_colors(stroke=color, fill=_rgb(fill, color) if fill else None)
        return annot
    if kind in ("line", "arrow"):
        annot = page.add_line_annot(_point(page, g["start"]), _point(page, g["end"]))
        if kind == "arrow":
            annot.set_line_ends(pymupdf.PDF_ANNOT_LE_NONE, pymupdf.PDF_ANNOT_LE_OPEN_ARROW)
        annot.set_colors(stroke=color)
        return annot
    return None


def _describe(annot: pymupdf.Annot, a: ExportAnnotation) -> None:
    """Author, comment text, opacity and border width of a written annotation."""
    if a.type not in ("note",):
        info: dict[str, str] = {"title": a.author}
        text = _text(a)
        if text and a.type != "freetext":
            info["content"] = text
        annot.set_info(info)
    else:
        annot.set_info(title=a.author)
    opacity = a.style.get("opacity")
    # Redaction marks are always opaque black (MuPDF rejects styling them).
    if a.type != "redaction" and isinstance(opacity, (int, float)) and 0 < opacity <= 1:
        annot.set_opacity(float(opacity))
    width = a.style.get("stroke_width")
    if (
        isinstance(width, (int, float))
        and width > 0
        and a.type
        in (
            "ink",
            "rectangle",
            "ellipse",
            "line",
            "arrow",
        )
    ):
        annot.set_border(width=float(width))


def _stamp_signature(page: pymupdf.Page, a: ExportAnnotation) -> bool:
    """Signatures are always burned into the page: an editable signature means nothing."""
    g = a.geometry
    x0, y0, x1, y1 = (float(v) for v in g["rect"])
    color = _rgb(a.style.get("color"), (0.05, 0.1, 0.35))
    strokes = g.get("strokes")
    if strokes:
        width = max(0.6, min(3.0, (y1 - y0) / 30))
        shape = page.new_shape()
        m = page.transformation_matrix
        for stroke in strokes:
            points = [pymupdf.Point(x0 + u * (x1 - x0), y1 - v * (y1 - y0)) * m for u, v in stroke]
            if len(points) == 1:
                points.append(points[0] + (0.3, 0.3))
            shape.draw_polyline(points)
        shape.finish(color=color, width=width, closePath=False, lineCap=1, lineJoin=1)
        shape.commit()
        return True
    text = (a.content or "").strip()
    if not text:
        return False
    box = _rect(page, g["rect"])
    size = max(6.0, min(48.0, min(box.height, box.width) * 0.6))
    while size > 6 and pymupdf.get_text_length(text, fontname="tiit", fontsize=size) > max(
        box.width, box.height
    ):
        size -= 1
    # `box` is in unrotated page space, so the text runs along the page's own x axis, as the
    # stored rect does (the viewer turns both with the page).
    rc = page.insert_textbox(box, text, fontname="tiit", fontsize=size, color=color, align=1)
    return rc >= 0


def export_with_annotations(
    src: Path,
    dst: Path,
    annotations: Sequence[ExportAnnotation],
    *,
    flatten: bool,
    form_values: Mapping[str, FieldValue] | None = None,
) -> ExportReport:
    try:
        doc = pymupdf.open(src)
    except Exception as exc:
        raise PdfRejectedError("invalid_pdf", "The PDF could not be read") from exc
    written = skipped = 0
    try:
        if form_values:
            fill_fields(doc, form_values)
        for a in annotations:
            if not 0 <= a.page_index < doc.page_count:
                skipped += 1
                continue
            page = doc[a.page_index]
            if a.type == "signature":
                try:
                    stamped = _stamp_signature(page, a)
                except (KeyError, IndexError, TypeError, ValueError):
                    stamped = False
                written, skipped = written + stamped, skipped + (not stamped)
                continue
            try:
                annot = _add(page, a)
            except (KeyError, IndexError, TypeError, ValueError):
                annot = None
            if annot is None:
                skipped += 1
                continue
            _describe(annot, a)
            annot.update()
            written += 1
        if flatten:
            doc.bake(annots=True, widgets=True)
        doc.save(dst, garbage=3, deflate=True)
    finally:
        doc.close()
    return ExportReport(written=written, skipped=skipped)
