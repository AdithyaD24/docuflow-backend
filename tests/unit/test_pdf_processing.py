from __future__ import annotations

from pathlib import Path

import pikepdf
import pytest

from app.pdf.errors import PdfRejectedError
from app.pdf.extract import extract_pages, render_thumbnails
from app.pdf.sanitize import SanitizeLimits, has_pdf_magic, sanitize_pdf
from tests import pdf_factory as f


def test_magic_bytes() -> None:
    assert has_pdf_magic(b"%PDF-1.7\n...")
    assert has_pdf_magic(b"\xef\xbb\xbfjunk%PDF-1.4")  # leading junk tolerated
    assert not has_pdf_magic(b"PK\x03\x04 zip")
    assert not has_pdf_magic(b"x" * 2000 + b"%PDF-")  # beyond the first KB


def test_clean_pdf_is_packed_for_the_viewer_and_counted(tmp_path: Path) -> None:
    out = tmp_path / "out.pdf"
    report = sanitize_pdf(f.text_pdf(tmp_path / "in.pdf", pages=4), out)
    assert report.page_count == 4
    assert report.removed_actions == 0
    f.assert_viewer_optimized(out)
    with pikepdf.open(out) as pdf:
        assert not pdf.is_encrypted


def test_active_content_is_stripped(tmp_path: Path) -> None:
    src = f.malicious_pdf(tmp_path / "evil.pdf")
    assert f.contains(src, b"pwned")
    out = tmp_path / "clean.pdf"
    report = sanitize_pdf(src, out)

    assert report.removed_actions >= 3  # OpenAction, page /AA, Launch link
    assert report.removed_javascript_names
    assert report.removed_xfa
    assert not f.contains(out, b"pwned")
    assert not f.contains(out, b"calc.exe")
    with pikepdf.open(out) as pdf:
        assert "/OpenAction" not in pdf.Root
        assert "/XFA" not in pdf.Root.AcroForm
        assert "/AA" not in pdf.pages[0].obj
        assert len(pdf.pages) == 2  # content survives


def test_password_protected_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(PdfRejectedError) as exc:
        sanitize_pdf(f.encrypted_pdf(tmp_path / "e.pdf"), tmp_path / "o.pdf")
    assert exc.value.code == "encrypted"


def test_owner_restrictions_are_removed(tmp_path: Path) -> None:
    out = tmp_path / "o.pdf"
    report = sanitize_pdf(f.owner_locked_pdf(tmp_path / "e.pdf"), out)
    assert report.had_owner_password
    with pikepdf.open(out) as pdf:
        assert not pdf.is_encrypted


def test_not_a_pdf(tmp_path: Path) -> None:
    src = tmp_path / "x.pdf"
    src.write_bytes(b"MZ\x90\x00 definitely an exe")
    with pytest.raises(PdfRejectedError) as exc:
        sanitize_pdf(src, tmp_path / "o.pdf")
    assert exc.value.code == "not_a_pdf"


def test_garbage_after_header_is_corrupt(tmp_path: Path) -> None:
    src = tmp_path / "x.pdf"
    src.write_bytes(b"%PDF-1.7\n" + b"\x00garbage" * 50)
    with pytest.raises(PdfRejectedError) as exc:
        sanitize_pdf(src, tmp_path / "o.pdf")
    assert exc.value.code in {"corrupt", "empty"}


def test_truncated_pdf_is_repaired(tmp_path: Path) -> None:
    good = f.text_pdf(tmp_path / "g.pdf", pages=2).read_bytes()
    src = tmp_path / "t.pdf"
    src.write_bytes(good[: good.rfind(b"xref")])  # drop xref table + trailer
    report = sanitize_pdf(src, tmp_path / "o.pdf")
    assert report.page_count == 2
    assert report.repaired


def test_page_limit_blocks_bombs(tmp_path: Path) -> None:
    with pytest.raises(PdfRejectedError) as exc:
        sanitize_pdf(
            f.text_pdf(tmp_path / "big.pdf", pages=6),
            tmp_path / "o.pdf",
            limits=SanitizeLimits(max_pages=5),
        )
    assert exc.value.code == "too_many_pages"


def test_extract_geometry_rotation_and_text(tmp_path: Path) -> None:
    result = extract_pages(f.text_pdf(tmp_path / "p.pdf", pages=3, rotate_last=90))
    assert [p.index for p in result.pages] == [0, 1, 2]
    first = result.pages[0]
    assert (first.width_pt, first.height_pt) == (612, 792)
    assert "quarterly invoice" in first.text
    assert result.pages[2].rotation == 90
    assert result.pages[2].width_pt == 612  # unrotated box; viewer applies rotation
    assert not result.is_scanned


def test_image_only_pdf_is_detected_as_scanned(tmp_path: Path) -> None:
    assert extract_pages(f.image_only_pdf(tmp_path / "s.pdf")).is_scanned


def test_thumbnails_are_200px_png_in_page_order(tmp_path: Path) -> None:
    import pymupdf  # noqa: PLC0415

    thumbs = list(render_thumbnails(f.text_pdf(tmp_path / "p.pdf", pages=2, rotate_last=90)))
    assert [i for i, _ in thumbs] == [0, 1]
    for _, png in thumbs:
        assert png.startswith(b"\x89PNG")
        assert pymupdf.Pixmap(png).width == 200
    rotated = pymupdf.Pixmap(thumbs[1][1])
    assert rotated.height < rotated.width  # landscape after 90° rotation
