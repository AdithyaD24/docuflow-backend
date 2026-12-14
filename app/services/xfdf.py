"""XFDF (ISO 19444-1) export and import for annotations (spec §2, §7).

XFDF and DocuFlow share the coordinate system (PDF user space, unrotated, origin bottom-left),
so positions carry over unchanged. Parsing uses `defusedxml`, which rejects DTDs and entity
expansion (XXE, billion laughs); input size is capped by the API before it gets here.

Mapping:

| DocuFlow | XFDF |
|---|---|
| highlight / underline / strikeout | `highlight` / `underline` / `strikeout` (+ `coords` quads) |
| redaction | `redact` |
| note | `text` |
| freetext | `freetext` (+ `defaultappearance`, `defaultstyle`) |
| ink | `ink` (+ `inklist/gesture`) |
| rectangle / ellipse | `square` / `circle` |
| line / arrow | `line` (arrow: `tail="OpenArrow"`) |
| stamp, signature | `stamp` (signature: `icon="Signature"`, no image yet) |
| comments on an annotation | `text` replies with `inreplyto` (export only) |
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET  # building only; parsing uses defusedxml
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring

from app.core.errors import BadRequestError
from app.models.enums import AnnotationType

XFDF_NS = "http://ns.adobe.com/xfdf/"
XFDF_MEDIA_TYPE = "application/vnd.adobe.xfdf"
MAX_IMPORT_ANNOTATIONS = 5_000

_MARKUP_TAG = {
    AnnotationType.HIGHLIGHT: "highlight",
    AnnotationType.UNDERLINE: "underline",
    AnnotationType.STRIKEOUT: "strikeout",
    AnnotationType.REDACTION: "redact",
}
_SHAPE_TAG = {AnnotationType.RECTANGLE: "square", AnnotationType.ELLIPSE: "circle"}
_TAG_MARKUP = {v: k for k, v in _MARKUP_TAG.items()}
_TAG_SHAPE = {v: k for k, v in _SHAPE_TAG.items()}
_ICON_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


# ------------------------------------------------------------------ export


@dataclass(frozen=True, slots=True)
class ExportReply:
    id: str
    author: str
    body: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ExportAnnotation:
    id: str
    page_index: int
    type: AnnotationType
    geometry: dict[str, Any]
    style: dict[str, Any]
    content: str | None
    author: str
    created_at: datetime
    updated_at: datetime
    replies: Sequence[ExportReply] = ()


def _num(v: float) -> str:
    text = f"{v:.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def _nums(values: Iterable[float]) -> str:
    return ",".join(_num(v) for v in values)


def pdf_date(value: datetime) -> str:
    return value.astimezone(UTC).strftime("D:%Y%m%d%H%M%S+00'00'")


def _bbox(points: Iterable[Sequence[float]], pad: float = 0.0) -> list[float]:
    pts = list(points)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]


def _quads(rects: Sequence[Sequence[float]]) -> list[float]:
    """XFDF quad order per rect: upper-left, upper-right, lower-left, lower-right."""
    out: list[float] = []
    for x0, y0, x1, y1 in rects:
        out += [x0, y1, x1, y1, x0, y0, x1, y0]
    return out


def _union(rects: Sequence[Sequence[float]]) -> list[float]:
    return _bbox([(r[0], r[1]) for r in rects] + [(r[2], r[3]) for r in rects])


def _freetext_appearance(style: dict[str, Any]) -> list[ET.Element]:
    size = _num(float(style.get("font_size", 12)))
    color = style.get("color", "#000000")
    r, g, b = (int(color[i : i + 2], 16) / 255 for i in (1, 3, 5))
    da = ET.Element("defaultappearance")
    da.text = f"{_num(r)} {_num(g)} {_num(b)} rg /Helv {size} Tf"
    ds = ET.Element("defaultstyle")
    ds.text = f"font: Helvetica {size}pt; color: {color}"
    return [da, ds]


def _shape(a: ExportAnnotation, attrs: dict[str, str]) -> tuple[str, list[ET.Element]]:  # noqa: PLR0911
    """Tag name and child elements for `a`; fills in its geometry attributes."""
    g, s = a.geometry, a.style
    width = float(s.get("stroke_width", 1.0))
    if a.type in _MARKUP_TAG:
        attrs["rect"] = _nums(_union(g["rects"]))
        attrs["coords"] = _nums(_quads(g["rects"]))
        return _MARKUP_TAG[a.type], []
    if a.type is AnnotationType.INK:
        attrs["rect"] = _nums(_bbox([p for path in g["paths"] for p in path], width / 2))
        attrs["width"] = _num(width)
        inklist = ET.Element("inklist")
        for path in g["paths"]:
            ET.SubElement(inklist, "gesture").text = ";".join(_nums(p) for p in path)
        return "ink", [inklist]
    if a.type in (AnnotationType.LINE, AnnotationType.ARROW):
        attrs["rect"] = _nums(_bbox([g["start"], g["end"]], width / 2 + 4))
        attrs |= {"start": _nums(g["start"]), "end": _nums(g["end"]), "head": "None"}
        attrs["tail"] = "OpenArrow" if a.type is AnnotationType.ARROW else "None"
        attrs["width"] = _num(width)
        return "line", []
    attrs["rect"] = _nums(g["rect"])
    if a.type in _SHAPE_TAG:
        attrs["width"] = _num(width)
        return _SHAPE_TAG[a.type], []
    if a.type is AnnotationType.NOTE:
        attrs["icon"] = s.get("icon", "Comment")
        return "text", []
    if a.type is AnnotationType.FREETEXT:
        attrs.pop("color", None)  # the text color lives in the appearance
        return "freetext", _freetext_appearance(s)
    attrs["icon"] = "Signature" if a.type is AnnotationType.SIGNATURE else s.get("icon", "Draft")
    return "stamp", []


def _element(a: ExportAnnotation) -> ET.Element:
    s = a.style
    attrs: dict[str, str] = {
        "page": str(a.page_index),
        "name": a.id,
        "title": a.author,
        "creationdate": pdf_date(a.created_at),
        "date": pdf_date(a.updated_at),
        "flags": "print",
    }
    if "color" in s:
        attrs["color"] = s["color"]
    if "opacity" in s:
        attrs["opacity"] = _num(s["opacity"])
    if "fill_color" in s:
        attrs["interior-color"] = s["fill_color"]
    tag, children = _shape(a, attrs)
    el = ET.Element(tag, attrs)
    if a.content:
        ET.SubElement(el, "contents").text = a.content
    el.extend(children)
    return el


def export_xfdf(annotations: Sequence[ExportAnnotation], *, file_name: str) -> bytes:
    root = ET.Element("xfdf", {"xmlns": XFDF_NS, "xml:space": "preserve"})
    annots = ET.SubElement(root, "annots")
    for a in annotations:
        el = _element(a)
        annots.append(el)
        for reply in a.replies:
            r = ET.SubElement(
                annots,
                "text",
                {
                    "page": el.attrib["page"],
                    "rect": el.attrib["rect"],
                    "name": reply.id,
                    "title": reply.author,
                    "creationdate": pdf_date(reply.created_at),
                    "date": pdf_date(reply.created_at),
                    "inreplyto": a.id,
                    "icon": "Comment",
                    "flags": "print,nozoom,norotate",
                },
            )
            ET.SubElement(r, "contents").text = reply.body
    ET.SubElement(root, "f", {"href": file_name})
    ET.indent(root, space="  ")
    data: bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return data


# ------------------------------------------------------------------ import


@dataclass(frozen=True, slots=True)
class ParsedAnnotation:
    element: str
    page_index: int
    type: AnnotationType
    geometry: dict[str, Any]
    style: dict[str, Any]
    content: str | None


@dataclass(frozen=True, slots=True)
class Skipped:
    element: str
    page: int | None
    reason: str


@dataclass
class ParseResult:
    annotations: list[ParsedAnnotation] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)


class _MalformedError(ValueError):
    pass


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _floats(raw: str | None, *, count: int | None = None) -> list[float]:
    if raw is None:
        raise _MalformedError("missing coordinates")
    try:
        values = [float(v) for v in re.split(r"[,\s]+", raw.strip()) if v]
    except ValueError as exc:
        raise _MalformedError("malformed number") from exc
    if count is not None and len(values) != count:
        raise _MalformedError(f"expected {count} numbers")
    if not all(math.isfinite(v) for v in values):
        raise _MalformedError("malformed number")
    return values


def _child(el: ET.Element, name: str) -> ET.Element | None:
    return next((c for c in el if _local(c.tag) == name), None)


def _contents(el: ET.Element) -> str | None:
    node = _child(el, "contents")
    if node is None:
        node = _child(el, "contents-richtext")
    if node is None:
        return None
    text = "".join(node.itertext()).strip()
    return text or None


def _style(el: ET.Element) -> dict[str, Any]:
    style: dict[str, Any] = {}
    color = el.get("color")
    if color and _COLOR_RE.match(color):
        style["color"] = color.lower()
    fill = el.get("interior-color")
    if fill and _COLOR_RE.match(fill):
        style["fill_color"] = fill.lower()
    try:
        if (opacity := el.get("opacity")) is not None:
            style["opacity"] = min(max(float(opacity), 0.0), 1.0)
        if (width := el.get("width")) is not None:
            style["stroke_width"] = min(max(float(width), 0.0), 72.0)
    except ValueError as exc:
        raise _MalformedError("malformed style") from exc
    icon = el.get("icon")
    if icon and _ICON_RE.match(icon):
        style["icon"] = icon
    return style


def _freetext_style(el: ET.Element, style: dict[str, Any]) -> None:
    ds = _child(el, "defaultstyle")
    da = _child(el, "defaultappearance")
    size: str | None = None
    if ds is not None and ds.text:
        if m := re.search(r"(\d+(?:\.\d+)?)pt", ds.text):
            size = m[1]
        if m := re.search(r"color\s*:\s*(#[0-9a-fA-F]{6})", ds.text):
            style["color"] = m[1].lower()
    if size is None and da is not None and da.text and (m := re.search(r"([\d.]+)\s+Tf", da.text)):
        size = m[1]
    if size is not None:
        style["font_size"] = min(max(float(size), 4.0), 144.0)


def _rects_from_quads(values: list[float]) -> list[list[float]]:
    if not values or len(values) % 8:
        raise _MalformedError("coords must hold groups of 8 numbers")
    return [
        _bbox([(values[i + k], values[i + k + 1]) for k in range(0, 8, 2)])
        for i in range(0, len(values), 8)
    ]


def _parse_one(el: ET.Element, tag: str) -> ParsedAnnotation:
    try:
        page = int(el.get("page", ""))
    except ValueError as exc:
        raise _MalformedError("missing or malformed page") from exc
    style = _style(el)
    content = _contents(el)
    geometry: dict[str, Any]

    if tag in _TAG_MARKUP:
        kind = _TAG_MARKUP[tag]
        coords = el.get("coords")
        geometry = {
            "rects": _rects_from_quads(_floats(coords))
            if coords
            else [_floats(el.get("rect"), count=4)]
        }
    elif tag == "ink":
        kind = AnnotationType.INK
        inklist = _child(el, "inklist")
        gestures = (
            [g.text or "" for g in inklist if _local(g.tag) == "gesture"]
            if inklist is not None
            else []
        )
        paths = []
        for gesture in gestures:
            points = [_floats(p, count=2) for p in gesture.split(";") if p.strip()]
            if points:
                paths.append(points)
        if not paths:
            raise _MalformedError("ink without gestures")
        geometry = {"paths": paths}
    elif tag == "line":
        tail, head = el.get("tail", ""), el.get("head", "")
        kind = AnnotationType.ARROW if "Arrow" in tail + head else AnnotationType.LINE
        start, end = _floats(el.get("start"), count=2), _floats(el.get("end"), count=2)
        if "Arrow" in head and "Arrow" not in tail:
            start, end = end, start  # DocuFlow draws the arrowhead at `end`
        geometry = {"start": start, "end": end}
    else:
        kind = {
            **_TAG_SHAPE,
            "text": AnnotationType.NOTE,
            "freetext": AnnotationType.FREETEXT,
            "stamp": AnnotationType.STAMP,
        }[tag]
        geometry = {"rect": _floats(el.get("rect"), count=4)}
        if kind is AnnotationType.FREETEXT:
            _freetext_style(el, style)
    return ParsedAnnotation(tag, page, kind, geometry, style, content)


SUPPORTED_TAGS = frozenset({*_TAG_MARKUP, *_TAG_SHAPE, "ink", "line", "text", "freetext", "stamp"})


def parse_xfdf(data: bytes) -> ParseResult:
    """Supported annotations from an XFDF document, plus what was skipped and why.

    Replies (`inreplyto`) and popups are skipped: DocuFlow keeps discussion in comment threads.
    """
    try:
        root = fromstring(data, forbid_dtd=True)
    except (ET.ParseError, DefusedXmlException, ValueError) as exc:
        raise BadRequestError("The file is not valid XFDF", code="invalid_xfdf") from exc
    if _local(root.tag) != "xfdf":
        raise BadRequestError("The file is not valid XFDF", code="invalid_xfdf")

    result = ParseResult()
    annots = _child(root, "annots")
    for el in annots if annots is not None else []:
        tag = _local(el.tag)
        page = int(p) if (p := el.get("page", "")).isdigit() else None
        if el.get("inreplyto"):
            result.skipped.append(Skipped(tag, page, "replies are not imported"))
            continue
        if tag not in SUPPORTED_TAGS:
            result.skipped.append(Skipped(tag, page, "unsupported annotation type"))
            continue
        try:
            result.annotations.append(_parse_one(el, tag))
        except _MalformedError as exc:
            result.skipped.append(Skipped(tag, page, str(exc)))
        if len(result.annotations) > MAX_IMPORT_ANNOTATIONS:
            break
    return result
