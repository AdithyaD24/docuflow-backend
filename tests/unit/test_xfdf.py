"""XFDF export/import (Phase 4): round trips, Acrobat conventions and hostile input."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from defusedxml.ElementTree import fromstring

from app.core.errors import BadRequestError
from app.models.enums import AnnotationType as T
from app.schemas.annotation import validate_geometry
from app.services import xfdf
from app.services.mentions import excerpt, parse_mentions, plain_text
from tests.unit.test_annotation_schemas import VALID

NOW = datetime(2026, 12, 11, 12, 30, tzinfo=UTC)
NS = "{http://ns.adobe.com/xfdf/}"


def item(kind: T, geometry: dict[str, Any], **style: Any) -> xfdf.ExportAnnotation:
    return xfdf.ExportAnnotation(
        id=f"id-{kind.value}",
        page_index=1,
        type=kind,
        geometry=geometry,
        style=style,
        content=f"about {kind.value}",
        author="Ada",
        created_at=NOW,
        updated_at=NOW,
    )


def test_round_trip_keeps_type_page_geometry_and_style() -> None:
    kinds = [k for k in T if k is not T.SIGNATURE]  # signatures export as stamps (no image yet)
    items = [item(k, VALID[k], color="#ff0000", opacity=0.5) for k in kinds]
    parsed = xfdf.parse_xfdf(xfdf.export_xfdf(items, file_name="a.pdf"))

    assert parsed.skipped == []
    assert [p.type for p in parsed.annotations] == kinds
    for p, original in zip(parsed.annotations, items, strict=True):
        assert p.page_index == 1
        assert p.content == original.content
        assert p.style.get("opacity") == 0.5
        assert validate_geometry(p.type, p.geometry) == validate_geometry(
            original.type, original.geometry
        ), p.type


def test_markup_uses_acrobat_quad_order_and_union_rect() -> None:
    data = xfdf.export_xfdf(
        [item(T.HIGHLIGHT, {"rects": [[10, 20, 30, 40], [10, 0, 50, 15]]})], file_name="a.pdf"
    )
    el = fromstring(data).find(f"{NS}annots/{NS}highlight")
    assert el is not None
    # upper-left, upper-right, lower-left, lower-right
    assert el.get("coords") == "10,40,30,40,10,20,30,20,10,15,50,15,10,0,50,0"
    assert el.get("rect") == "10,0,50,40"
    assert el.get("page") == "1"
    assert el.get("creationdate") == "D:20261211123000+00'00'"


def test_arrow_and_freetext_details() -> None:
    data = xfdf.export_xfdf(
        [
            item(T.ARROW, {"start": [0, 0], "end": [10, 10]}),
            item(T.FREETEXT, {"rect": [0, 0, 10, 10]}, color="#336699", font_size=18),
        ],
        file_name="a.pdf",
    )
    root = fromstring(data)
    line = root.find(f"{NS}annots/{NS}line")
    assert line is not None and line.get("tail") == "OpenArrow" and line.get("head") == "None"
    parsed = xfdf.parse_xfdf(data).annotations
    assert parsed[1].style == {"color": "#336699", "font_size": 18.0}


def test_replies_are_exported_and_skipped_on_import() -> None:
    a = item(T.NOTE, VALID[T.NOTE])
    a = replace(a, replies=[xfdf.ExportReply("r1", "Bo", "ok", NOW)])
    data = xfdf.export_xfdf([a], file_name="a.pdf")
    reply = [e for e in fromstring(data).iter() if e.get("inreplyto")]
    assert len(reply) == 1 and reply[0].get("inreplyto") == a.id
    parsed = xfdf.parse_xfdf(data)
    assert len(parsed.annotations) == 1
    assert parsed.skipped[0].reason == "replies are not imported"


def test_head_arrow_is_flipped_so_the_head_is_at_end() -> None:
    doc = b"""<xfdf xmlns="http://ns.adobe.com/xfdf/"><annots>
      <line page="0" start="1,2" end="3,4" head="ClosedArrow" tail="None"/>
    </annots></xfdf>"""
    (p,) = xfdf.parse_xfdf(doc).annotations
    assert p.type is T.ARROW and p.geometry == {"start": [3.0, 4.0], "end": [1.0, 2.0]}


def test_unsupported_and_malformed_entries_are_reported() -> None:
    doc = b"""<?xml version="1.0"?><xfdf><annots>
      <polygon page="0" vertices="1,1;2,2"/>
      <square page="x" rect="0,0,1,1"/>
      <square page="0" rect="0,0,1"/>
      <ink page="0"><inklist/></ink>
      <highlight page="0" rect="0,0,10,10"/>
    </annots></xfdf>"""
    parsed = xfdf.parse_xfdf(doc)
    assert [p.type for p in parsed.annotations] == [T.HIGHLIGHT]
    assert parsed.annotations[0].geometry == {"rects": [[0.0, 0.0, 10.0, 10.0]]}
    assert [s.element for s in parsed.skipped] == ["polygon", "square", "square", "ink"]


@pytest.mark.parametrize(
    "doc",
    [
        b"not xml",
        b"<root/>",
        b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
        b"<xfdf><annots><text page='0' rect='0,0,1,1'><contents>&e;</contents></text>"
        b"</annots></xfdf>",
        b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
        b"<xfdf>&b;</xfdf>",
    ],
)
def test_hostile_or_invalid_xml_is_rejected(doc: bytes) -> None:
    with pytest.raises(BadRequestError) as err:
        xfdf.parse_xfdf(doc)
    assert err.value.code == "invalid_xfdf"


# ------------------------------------------------------------------ mentions


def test_mentions_are_parsed_by_id_unique_and_capped() -> None:
    a = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
    b = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5c"
    body = f"Hi @[Ada L](user:{a}) and @[Bo](user:{b}), again @[Ada](user:{a}); @[x](user:nope)"
    assert [str(u) for u in parse_mentions(body)] == [a, b]
    assert plain_text(body).startswith("Hi @Ada L and @Bo, again @Ada;")
    many = " ".join(f"@[u](user:{a[:-3]}{i:03x})" for i in range(30))
    assert len(parse_mentions(many)) == 20


def test_excerpt_collapses_whitespace_and_truncates() -> None:
    assert excerpt("a\n\n  b") == "a b"
    assert len(excerpt("x" * 500)) == 140
