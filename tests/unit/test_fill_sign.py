"""Forms, signatures, snippets and OCR (Phase 8) against real PDFs."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import ClassVar

import pymupdf
import pytest
from pydantic import ValidationError

from app.core.errors import UnprocessableError
from app.models import FormField
from app.models.enums import AnnotationType
from app.pdf import ocr as ocr_mod
from app.pdf.errors import PdfRejectedError
from app.pdf.export import ExportAnnotation, export_with_annotations
from app.pdf.extract import extract_pages
from app.pdf.forms import fill_file, read_fields
from app.repositories.fill_sign import MATCH_END, MATCH_START
from app.schemas.annotation import validate_geometry
from app.schemas.fill_sign import SignatureCreate
from app.services.fill_sign import parse_snippet, validate_values
from app.worker.pipelines.processing import form_field_rows
from tests import pdf_factory as f


def _by_name(path: Path) -> dict[str, object]:
    return {x.name: x for x in read_fields(path)}


class TestReadFields:
    def test_lists_every_kind_with_pdf_space_rects(self, tmp_path: Path) -> None:
        fields = _by_name(f.form_pdf(tmp_path / "form.pdf"))
        assert set(fields) == {"full_name", "notes", "agree", "country", "reference"}
        name = read_fields(tmp_path / "form.pdf")[0]
        assert name.type == "text"
        assert name.max_length == 40
        # PyMuPDF's top-left (72, 80)-(300, 100) on a 792 pt page → PDF y up: 692..712.
        assert name.rect == (72.0, 692.0, 300.0, 712.0)
        agree, country, ref = (
            fields["agree"],
            fields["country"],
            fields["reference"],
        )
        assert agree.type == "checkbox" and agree.export_value and agree.value is False  # type: ignore[attr-defined]
        assert country.type == "choice" and country.options == ("India", "France", "Peru")  # type: ignore[attr-defined]
        assert country.value == "India"  # type: ignore[attr-defined]
        assert ref.read_only and ref.value == "REF-7"  # type: ignore[attr-defined]
        assert fields["notes"].multiline  # type: ignore[attr-defined]

    def test_plain_pdf_has_no_fields(self, tmp_path: Path) -> None:
        assert read_fields(f.text_pdf(tmp_path / "plain.pdf")) == []

    def test_rows_for_the_database(self, tmp_path: Path) -> None:
        version = uuid.uuid4()
        rows = form_field_rows(version, read_fields(f.form_pdf(tmp_path / "form.pdf")))
        assert {r.name for r in rows} >= {"full_name", "agree"}
        assert all(r.version_id == version and len(r.rect) == 4 for r in rows)


class TestFill:
    def test_values_land_in_the_file(self, tmp_path: Path) -> None:
        src = f.form_pdf(tmp_path / "form.pdf")
        filled, skipped = fill_file(
            src,
            tmp_path / "out.pdf",
            {
                "full_name": "Ada Lovelace",
                "agree": True,
                "country": "Peru",
                "reference": "changed",  # read-only: ignored
                "missing": "x",
            },
        )
        assert (filled, skipped) == (3, 2)
        after = _by_name(tmp_path / "out.pdf")
        assert after["full_name"].value == "Ada Lovelace"  # type: ignore[attr-defined]
        assert after["agree"].value is True  # type: ignore[attr-defined]
        assert after["country"].value == "Peru"  # type: ignore[attr-defined]
        assert after["reference"].value == "REF-7"  # type: ignore[attr-defined]

    def test_unknown_choice_is_skipped(self, tmp_path: Path) -> None:
        src = f.form_pdf(tmp_path / "form.pdf")
        assert fill_file(src, tmp_path / "o.pdf", {"country": "Atlantis"}) == (0, 1)

    def test_export_writes_values_and_flatten_bakes_them(self, tmp_path: Path) -> None:
        src = f.form_pdf(tmp_path / "form.pdf")
        values: dict[str, str | bool] = {"full_name": "Grace Hopper", "agree": True}
        export_with_annotations(src, tmp_path / "live.pdf", [], flatten=False, form_values=values)
        assert _by_name(tmp_path / "live.pdf")["full_name"].value == "Grace Hopper"  # type: ignore[attr-defined]

        export_with_annotations(src, tmp_path / "flat.pdf", [], flatten=True, form_values=values)
        with pymupdf.open(tmp_path / "flat.pdf") as doc:
            page = doc[0]
            assert list(page.widgets()) == []
            assert "Grace Hopper" in page.get_text()


def _field(name: str, kind: str, **kw: object) -> FormField:
    return FormField(
        name=name,
        field_type=kind,
        page_index=0,
        rect=[0, 0, 10, 10],
        options=kw.get("options", []),
        export_value=kw.get("export_value"),
        read_only=bool(kw.get("read_only", False)),
        required=False,
        multiline=False,
        max_length=kw.get("max_length"),
    )


class TestValidateValues:
    FIELDS: ClassVar[list[FormField]] = [
        _field("name", "text", max_length=5),
        _field("ok", "checkbox", export_value="Yes"),
        _field("size", "radio", export_value="S"),
        _field("size", "radio", export_value="M"),
        _field("country", "choice", options=["India", "Peru"]),
        _field("ref", "text", read_only=True),
        _field("sig", "signature"),
    ]

    def test_accepts_matching_values_and_null(self) -> None:
        values: dict[str, str | bool | None] = {"name": "Ada", "ok": True, "size": "M"}
        assert validate_values(self.FIELDS, {**values, "country": None}) == {
            "name": "Ada",
            "ok": True,
            "size": "M",
            "country": None,
        }

    def test_reports_every_problem(self) -> None:
        with pytest.raises(UnprocessableError) as err:
            validate_values(
                self.FIELDS,
                {
                    "name": "too long",
                    "ok": "yes",
                    "size": "XL",
                    "country": "Atlantis",
                    "ref": "x",
                    "sig": "x",
                    "nope": "x",
                },
            )
        bad = {e["loc"][1] for e in err.value.errors}
        assert bad == {"name", "ok", "size", "country", "ref", "sig", "nope"}


class TestSignatures:
    def test_drawn_and_typed_shapes(self) -> None:
        drawn = SignatureCreate(kind="drawn", strokes=[[(0, 0.5), (1, 0.5)]], aspect_ratio=4)
        assert drawn.data() == {"strokes": [[(0, 0.5), (1, 0.5)]], "aspect_ratio": 4}
        assert SignatureCreate(kind="typed", text="  Ada  ").data()["text"] == "Ada"

    @pytest.mark.parametrize(
        "body",
        [
            {"kind": "drawn"},
            {"kind": "typed"},
            {"kind": "drawn", "strokes": [[[0, 2]]]},  # outside the unit box
            {"kind": "image"},
        ],
    )
    def test_rejects_bad_input(self, body: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            SignatureCreate.model_validate(body)

    def test_placed_geometry_keeps_strokes_and_drops_nulls(self) -> None:
        g = validate_geometry(
            AnnotationType.SIGNATURE, {"rect": [300, 100, 100, 50], "strokes": [[[0, 0], [1, 1]]]}
        )
        assert g == {"rect": [100.0, 50.0, 300.0, 100.0], "strokes": [[[0.0, 0.0], [1.0, 1.0]]]}
        assert validate_geometry(AnnotationType.SIGNATURE, {"rect": [0, 0, 1, 1]}) == {
            "rect": [0.0, 0.0, 1.0, 1.0]
        }
        with pytest.raises(UnprocessableError):
            validate_geometry(
                AnnotationType.SIGNATURE, {"rect": [0, 0, 1, 1], "strokes": [[[3, 0]]]}
            )

    @pytest.mark.parametrize("rotation", [0, 90])
    def test_export_burns_signatures_into_the_page(self, tmp_path: Path, rotation: int) -> None:
        src = f.text_pdf(tmp_path / "doc.pdf", pages=1, rotate_last=rotation)
        signatures = [
            ExportAnnotation(
                0, "signature", {"rect": [300, 100, 500, 160]}, {}, "Ada Lovelace", "Ada"
            ),
            ExportAnnotation(
                0,
                "signature",
                {"rect": [300, 200, 500, 260], "strokes": [[[0, 0.5], [0.5, 0.1], [1, 0.9]]]},
                {"color": "#112233"},
                None,
                "Ada",
            ),
        ]
        report = export_with_annotations(src, tmp_path / "out.pdf", signatures, flatten=False)
        assert (report.written, report.skipped) == (2, 0)
        with pymupdf.open(tmp_path / "out.pdf") as doc:
            page = doc[0]
            assert "Ada Lovelace" in page.get_text()
            assert list(page.annots()) == []  # part of the content, not editable annotations
            assert page.get_drawings()  # the drawn strokes


class TestSnippets:
    def test_offsets_from_markers(self) -> None:
        marked = f"the {MATCH_START}invoice{MATCH_END} total of {MATCH_START}2026{MATCH_END}"
        snippet = parse_snippet(marked)
        assert snippet.text == "the invoice total of 2026"
        assert [snippet.text[a:b] for a, b in snippet.highlights] == ["invoice", "2026"]

    def test_text_is_returned_verbatim_without_markup(self) -> None:
        snippet = parse_snippet("<script>alert(1)</script>")
        assert snippet.text == "<script>alert(1)</script>"
        assert snippet.highlights == []


class TestOcr:
    def test_rejects_odd_language_codes(self, tmp_path: Path) -> None:
        with pytest.raises(PdfRejectedError) as err:
            ocr_mod.ocr(tmp_path / "a.pdf", tmp_path / "b.pdf", language="eng; rm -rf /")
        assert err.value.code == "invalid_language"

    def test_reports_missing_tesseract(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ocr_mod, "available", lambda: False)
        with pytest.raises(PdfRejectedError) as err:
            ocr_mod.ocr(tmp_path / "a.pdf", tmp_path / "b.pdf")
        assert err.value.code == "ocr_unavailable"

    @pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract not installed")
    def test_scan_becomes_searchable(self, tmp_path: Path) -> None:
        src = f.scanned_text_pdf(tmp_path / "scan.pdf")
        assert extract_pages(src).is_scanned
        ocr_mod.ocr(src, tmp_path / "ocr.pdf")
        result = extract_pages(tmp_path / "ocr.pdf")
        assert not result.is_scanned
        assert "zanzibar" in result.pages[0].text.lower()
