"""Page operations and export on real files (Phase 6)."""

from __future__ import annotations

from pathlib import Path

import pikepdf
import pymupdf
import pytest

from app.pdf.errors import PdfRejectedError
from app.pdf.export import ExportAnnotation, export_with_annotations
from app.pdf.ops import (
    PageSpec,
    compress,
    insert,
    merge,
    organize,
    parse_ranges,
    select,
    split_groups,
)
from app.pdf.redact import encrypt, redact

FIXTURES = Path(__file__).parent.parent / "fixtures" / "pdfs"


def _numbered(path: Path, n: int, *, label: str = "P") -> Path:
    doc = pymupdf.open()
    for i in range(n):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 72), f"{label}{i + 1}")
    doc.save(path)
    doc.close()
    return path


def _labels(path: Path) -> list[str]:
    with pymupdf.open(path) as doc:
        return [page.get_text().strip() for page in doc]


def _rotations(path: Path) -> list[int]:
    with pikepdf.open(path) as pdf:
        return [int(p.obj.get("/Rotate", 0)) % 360 for p in pdf.pages]


@pytest.fixture
def five(tmp_path: Path) -> Path:
    return _numbered(tmp_path / "five.pdf", 5)


class TestParseRanges:
    def test_ranges_and_singles(self) -> None:
        assert parse_ranges("1-3, 5", 5) == [0, 1, 2, 4]
        assert parse_ranges(" 4 ", 5) == [3]

    @pytest.mark.parametrize("bad", ["0", "6", "3-2", "a", "1-", ""])
    def test_rejects(self, bad: str) -> None:
        with pytest.raises(ValueError, match=r"page|range|outside"):
            parse_ranges(bad, 5)


class TestOrganize:
    def test_reorder_rotate_delete_in_one_pass(self, five: Path, tmp_path: Path) -> None:
        dst = tmp_path / "out.pdf"
        mapping = organize(five, dst, [PageSpec(4), PageSpec(0, rotate=90), PageSpec(2, -90)])
        assert _labels(dst) == ["P5", "P1", "P3"]
        assert _rotations(dst) == [0, 90, 270]
        assert mapping == {0: 1, 1: None, 2: 2, 3: None, 4: 0}

    @pytest.mark.parametrize(
        ("specs", "code"),
        [
            ([], "no_pages"),
            ([PageSpec(0), PageSpec(0)], "invalid_pages"),
            ([PageSpec(9)], "invalid_pages"),
            ([PageSpec(0, rotate=45)], "invalid_rotation"),
        ],
    )
    def test_rejects(self, five: Path, tmp_path: Path, specs: list[PageSpec], code: str) -> None:
        with pytest.raises(PdfRejectedError) as exc:
            organize(five, tmp_path / "x.pdf", specs)
        assert exc.value.code == code

    def test_encrypted_and_garbage(self, tmp_path: Path) -> None:
        garbage = tmp_path / "garbage.pdf"
        garbage.write_bytes(b"not a pdf at all")
        for path, code in [
            (FIXTURES / "encrypted-password-docuflow.pdf", "encrypted"),
            (garbage, "invalid_pdf"),
        ]:
            with pytest.raises(PdfRejectedError) as exc:
                organize(path, tmp_path / "x.pdf", [PageSpec(0)])
            assert exc.value.code == code


class TestInsertSelectMerge:
    def test_insert_after_and_at_start(self, five: Path, tmp_path: Path) -> None:
        other = _numbered(tmp_path / "o.pdf", 2, label="X")
        dst = tmp_path / "out.pdf"
        mapping = insert(five, other, dst, after=1, pages=None)
        assert _labels(dst) == ["P1", "P2", "X1", "X2", "P3", "P4", "P5"]
        assert mapping == {0: 0, 1: 1, 2: 4, 3: 5, 4: 6}
        mapping = insert(five, other, dst, after=-1, pages=[1])
        assert _labels(dst)[:2] == ["X2", "P1"]
        assert mapping[0] == 1

    def test_insert_rejects_bad_position(self, five: Path, tmp_path: Path) -> None:
        with pytest.raises(PdfRejectedError):
            insert(five, five, tmp_path / "x.pdf", after=5, pages=None)
        with pytest.raises(PdfRejectedError):
            insert(five, five, tmp_path / "x.pdf", after=0, pages=[7])

    def test_select_and_split(self, five: Path, tmp_path: Path) -> None:
        dst = tmp_path / "s.pdf"
        select(five, dst, [3, 1])
        assert _labels(dst) == ["P4", "P2"]
        assert split_groups(5, ranges=None, every_n=2) == [[0, 1], [2, 3], [4]]
        assert split_groups(5, ranges=["1-2", "5"], every_n=None) == [[0, 1], [4]]
        with pytest.raises(ValueError, match="ranges or every_n"):
            split_groups(5, ranges=None, every_n=None)
        with pytest.raises(PdfRejectedError):
            select(five, dst, [])

    def test_merge(self, five: Path, tmp_path: Path) -> None:
        other = _numbered(tmp_path / "o.pdf", 3, label="X")
        dst = tmp_path / "m.pdf"
        merge([(five, [0]), (other, None)], dst)
        assert _labels(dst) == ["P1", "X1", "X2", "X3"]
        with pytest.raises(PdfRejectedError):
            merge([(five, [])], dst)
        with pytest.raises(PdfRejectedError):
            merge([(five, [10])], dst)


def test_compress_keeps_pages(tmp_path: Path) -> None:
    dst = tmp_path / "c.pdf"
    compress(FIXTURES / "scanned.pdf", dst)
    with pymupdf.open(FIXTURES / "scanned.pdf") as a, pymupdf.open(dst) as b:
        assert a.page_count == b.page_count
        assert a[0].rect == b[0].rect
    assert dst.stat().st_size <= (FIXTURES / "scanned.pdf").stat().st_size


def _annots(path: Path) -> list[tuple[str, dict[str, str], pymupdf.Rect]]:
    """(type, info, rect) of page 1's annotations, read while the page is alive."""
    with pymupdf.open(path) as doc:
        page = doc[0]
        return [(a.type[1], dict(a.info), pymupdf.Rect(a.rect)) for a in page.annots()]


def _ann(kind: str, geometry: dict[str, object], **kw: object) -> ExportAnnotation:
    return ExportAnnotation(
        page_index=int(kw.pop("page", 0)),  # type: ignore[call-overload]
        type=kind,
        geometry=geometry,
        style={"color": "#ff0000", "opacity": 0.5, "stroke_width": 2},
        content=kw.pop("content", None),  # type: ignore[arg-type]
        author="Alice",
        comments=(("Bob", "Agreed"),),
    )


ALL = [
    _ann("highlight", {"rects": [[72, 700, 200, 715]]}),
    _ann("underline", {"rects": [[72, 680, 200, 690]]}),
    _ann("strikeout", {"rects": [[72, 660, 200, 670]]}),
    _ann("note", {"rect": [300, 700, 320, 720]}, content="Check this"),
    _ann("freetext", {"rect": [72, 500, 300, 540]}, content="Hello"),
    _ann("ink", {"paths": [[[100, 400], [150, 420], [200, 400]]]}),
    _ann("rectangle", {"rect": [72, 300, 200, 350]}),
    _ann("ellipse", {"rect": [220, 300, 320, 350]}),
    _ann("arrow", {"start": [72, 250], "end": [200, 200]}),
    _ann("line", {"start": [72, 150], "end": [200, 150]}),
    _ann("redaction", {"rects": [[400, 100, 500, 120]]}),
]


class TestExport:
    def test_native_annotations_in_place(self, tmp_path: Path) -> None:
        src = _numbered(tmp_path / "one.pdf", 1)
        dst = tmp_path / "e.pdf"
        report = export_with_annotations(
            src, dst, [*ALL, _ann("note", {"rect": [0, 0, 1, 1]}, page=7)], flatten=False
        )
        assert report.written == len(ALL)
        assert report.skipped == 1
        annots = _annots(dst)
        kinds = {kind for kind, _, _ in annots}
        assert {"Highlight", "Underline", "StrikeOut", "Text", "FreeText", "Ink"} <= kinds
        assert {"Square", "Circle", "Line", "Redact"} <= kinds
        _, info, rect = next(a for a in annots if a[0] == "Highlight")
        assert info["title"] == "Alice"
        assert "Bob: Agreed" in info["content"]
        # PDF space (origin bottom-left) → top-left: y=700..715 becomes 127..142.
        assert rect.y0 == pytest.approx(842 - 715, abs=2)

    def test_rotated_page_keeps_position(self, tmp_path: Path) -> None:
        src = _numbered(tmp_path / "one.pdf", 1)
        with pymupdf.open(src) as doc:
            doc[0].set_rotation(90)
            doc.save(tmp_path / "rot.pdf")
        dst = tmp_path / "e.pdf"
        export_with_annotations(
            tmp_path / "rot.pdf",
            dst,
            [_ann("rectangle", {"rect": [72, 700, 200, 760]})],
            flatten=False,
        )
        with pymupdf.open(dst) as doc:
            page = doc[0]
            annot = next(iter(page.annots()))
            # The stored /Rect is in PDF space, exactly where the user drew it (±1pt border).
            _, raw = doc.xref_get_key(annot.xref, "Rect")
            x0, y0, x1, y1 = (float(v) for v in raw.strip("[]").split())
            assert (x0, y0, x1, y1) == pytest.approx((72, 700, 200, 760), abs=1.5)

    def test_flatten_burns_in(self, tmp_path: Path) -> None:
        src = _numbered(tmp_path / "one.pdf", 1)
        dst = tmp_path / "f.pdf"
        export_with_annotations(src, dst, ALL[:2] + ALL[4:5], flatten=True)
        assert _annots(dst) == []
        with pymupdf.open(dst) as doc:
            assert "Hello" in doc[0].get_text()

    def test_bad_geometry_is_skipped(self, tmp_path: Path) -> None:
        src = _numbered(tmp_path / "one.pdf", 1)
        report = export_with_annotations(
            src,
            tmp_path / "e.pdf",
            [_ann("ink", {"paths": []}), _ann("note", {}), _ann("wat", {"rect": [0, 0, 1, 1]})],
            flatten=False,
        )
        assert (report.written, report.skipped) == (0, 3)

    def test_unreadable(self, tmp_path: Path) -> None:
        garbage = tmp_path / "garbage.pdf"
        garbage.write_bytes(b"not a pdf at all")
        with pytest.raises(PdfRejectedError):
            export_with_annotations(garbage, tmp_path / "x.pdf", [], flatten=False)


class TestRedactAndEncrypt:
    def test_redacted_text_is_gone_from_the_file(self, tmp_path: Path) -> None:
        src = tmp_path / "secret.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), "Account number 4111-2222-3333 belongs here")
        page.insert_text((72, 200), "Public sentence stays")
        doc.set_metadata({"title": "4111-2222-3333"})
        doc.save(src)
        doc.close()
        # The secret line sits at y=100 (top-left) → about 742 in PDF space.
        dst = tmp_path / "redacted.pdf"
        assert redact(src, dst, {0: [[60, 735, 560, 752]], 5: [[0, 0, 1, 1]]}) == 1
        with pymupdf.open(dst) as out:
            text = out[0].get_text()
            assert "4111" not in text
            assert "Public sentence stays" in text
            assert "4111" not in str(out.metadata)
        # Not hidden under a box: absent from every decompressed stream in the file.
        with pikepdf.open(dst) as pdf:
            for obj in pdf.objects:
                if isinstance(obj, pikepdf.Stream):
                    assert b"4111" not in obj.read_bytes()

    def test_encrypt_requires_the_password(self, tmp_path: Path) -> None:
        src = _numbered(tmp_path / "plain.pdf", 1)
        dst = tmp_path / "locked.pdf"
        encrypt(src, dst, "correct horse")
        with pytest.raises(pikepdf.PasswordError):
            pikepdf.open(dst)
        with pikepdf.open(dst, password="correct horse") as pdf:
            assert len(pdf.pages) == 1
            assert pdf.encryption.R == 6
