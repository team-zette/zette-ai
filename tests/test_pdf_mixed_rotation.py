
"""Regression tests for mixed native-text/image PDFs with page rotation.

Run: python -m pytest tests/test_pdf_mixed_rotation.py -v
"""

import pymupdf
import pytest
from PIL import Image, ImageDraw

from parser import pdf_parser


@pytest.fixture
def mixed_pdf_factory(tmp_path):
    image_path = tmp_path / "ocr_region.png"
    image = Image.new("RGB", (200, 80), "white")
    ImageDraw.Draw(image).rectangle((10, 10, 190, 70), fill="black")
    image.save(image_path)

    def create(angle, *, image_rect=(500, 150, 700, 230), native_text="NATIVE LABEL"):
        pdf_path = tmp_path / f"mixed_{angle}.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=1000, height=400)
        page.insert_text((72, 80), native_text)
        page.insert_image(pymupdf.Rect(image_rect), filename=str(image_path))
        page.set_rotation(angle)
        doc.save(str(pdf_path))
        doc.close()
        return pdf_path

    return create


def _mock_ocr_with_full_image_box(monkeypatch):
    """Make OCR deterministic while exercising actual PDF region rendering."""
    monkeypatch.setattr(pdf_parser, "configure_tesseract", lambda: None)

    def fake_ocr(image, psm=3):
        width, height = image.size
        return {
            "text": ["OCRMARK"],
            "conf": ["99"],
            "left": [0],
            "top": [0],
            "width": [width],
            "height": [height],
            "block_num": [1],
            "par_num": [1],
            "line_num": [1],
        }

    monkeypatch.setattr(pdf_parser, "ocr_image_data", fake_ocr)


@pytest.mark.parametrize("rotation", [0, 90])
@pytest.mark.parametrize("refined", [False, True])
def test_tiled_scan_runs_page_ocr_and_maps_to_unrotated_page(tmp_path, monkeypatch, rotation, refined):
    image_path = tmp_path / "band.png"
    with Image.new("RGB", (200, 40), "white") as image:
        ImageDraw.Draw(image).rectangle((10, 10, 190, 30), fill="black")
        image.save(image_path)
    path = tmp_path / "bands.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=200, height=200)
        for y in range(0, 200, 40):
            page.insert_image(pymupdf.Rect(0, y, 200, y + 40), filename=str(image_path))
        page.set_rotation(rotation)
        document.save(path)
    _mock_ocr_with_full_image_box(monkeypatch)
    fake_ocr = pdf_parser.ocr_image_data
    rasters = []

    def count_ocr(image, psm=3):
        rasters.append(image.size)
        return fake_ocr(image, psm)

    monkeypatch.setattr(pdf_parser, "ocr_image_data", count_ocr)
    if refined:
        from dataclasses import replace

        def refine(raster, lines, ocr, deadline, *, max_pixels, max_passes, uncertain_only):
            assert raster.size == (600, 600)
            assert uncertain_only and max_passes == 2 and max_pixels >= 360_000
            assert ocr is count_ocr
            return [replace(lines[0], text="REFINED", bbox=(60, 90, 180, 120))], 0

        monkeypatch.setattr(pdf_parser, "refine_large_image", refine)
    result, = pdf_parser.extract_pdf_text(str(path))
    assert rasters == [(600, 600)] * 2
    if refined:
        expected = [20, 30, 60, 40] if rotation == 0 else [30, 140, 40, 180]
        assert result["blocks"] == [{"text": "REFINED", "bbox": expected, "source": "ocr"}]
    else:
        assert result["blocks"] == [{"text": "OCRMARK", "bbox": [0, 0, 200, 200], "source": "ocr"}]
    assert result["display_orientation_verified"] is (rotation == 0)


def test_disconnected_banners_do_not_trigger_page_ocr():
    rect = pymupdf.Rect(0, 0, 200, 200)
    regions = [pymupdf.Rect(0, y, 200, y + 15) for y in (0, 50, 100, 150)]
    assert not pdf_parser._is_tiled_scan(rect, regions)


def test_timeline_label_only_links_an_aligned_date():
    from parser.ocr_layout import Line

    label = Line("지원 접수", (20, 20, 90, 40), 90, (1, 1))
    other_column = Line("1 월 2 일", (220, 41, 300, 61), 90, (2, 1))
    date = Line("12 월 1 일 ~ 12 월 15 일", (20, 45, 170, 65), 90, (1, 2))
    joined, untouched = pdf_parser._link_schedule_lines([label, other_column, date], [190])
    assert joined.text == f"{label.text} {date.text}"
    assert joined.bbox == (20, 20, 170, 65)
    assert untouched == other_column


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_mixed_rotated_pdf_native_and_ocr_use_same_unrotated_coordinates(
    mixed_pdf_factory, monkeypatch, angle
):
    """Both block types must use the same PyMuPDF unrotated page space."""
    _mock_ocr_with_full_image_box(monkeypatch)
    pdf_path = mixed_pdf_factory(angle)

    pages = pdf_parser.extract_pdf_text(str(pdf_path))
    assert len(pages) == 1
    result = pages[0]
    assert result["display_orientation_verified"] is (angle == 0)
    assert "NATIVE LABEL" in result["text"]
    assert "OCRMARK" in result["text"]
    assert result["ocr_attempted"] is True

    native = [b for b in result["blocks"] if b["source"] == "native"]
    ocr = [b for b in result["blocks"] if b["source"] == "ocr"]
    assert len(native) == 1, (angle, result)
    assert len(ocr) == 1, (angle, result)

    # The original (unrotated) PDF image rectangle is known exactly.
    expected_image_rect = pymupdf.Rect(500, 150, 700, 230)
    actual_ocr_rect = pymupdf.Rect(ocr[0]["bbox"])
    assert actual_ocr_rect.is_empty is False
    for actual, expected in zip(actual_ocr_rect, expected_image_rect):
        assert actual == pytest.approx(expected, abs=1.0), (angle, actual_ocr_rect)

    with pymupdf.open(str(pdf_path)) as doc:
        page = doc[0]
        expected_native = pymupdf.Rect(page.get_text("blocks")[0][:4])
        # Validate against the UNROTATED page bounds, not page.rect for 90/270.
        unrotated_bounds = page.cropbox

    actual_native = pymupdf.Rect(native[0]["bbox"])
    for actual, expected in zip(actual_native, expected_native):
        assert actual == pytest.approx(expected, abs=0.1)
    assert unrotated_bounds.contains(actual_native)
    assert unrotated_bounds.contains(actual_ocr_rect)
    assert not actual_native.intersects(actual_ocr_rect)


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_mixed_rotated_pdf_ocr_region_does_not_shift_with_native_text(
    mixed_pdf_factory, monkeypatch, angle
):
    """Changing native text must not shift an unrelated OCR image's bbox."""
    _mock_ocr_with_full_image_box(monkeypatch)
    pdf_path = mixed_pdf_factory(angle, native_text="REPORT DEADLINE 2027-05-20")
    result = pdf_parser.extract_pdf_text(str(pdf_path))[0]
    assert "REPORT DEADLINE 2027-05-20" in result["text"]
    ocr = [b for b in result["blocks"] if b["source"] == "ocr"]
    assert len(ocr) == 1
    assert pymupdf.Rect(ocr[0]["bbox"]) == pymupdf.Rect(500, 150, 700, 230)


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_mixed_rotated_pdf_repeated_extraction_is_stable(
    mixed_pdf_factory, monkeypatch, angle
):
    """No coordinate accumulation or mutation between calls."""
    _mock_ocr_with_full_image_box(monkeypatch)
    pdf_path = mixed_pdf_factory(angle)
    first = pdf_parser.extract_pdf_text(str(pdf_path))
    second = pdf_parser.extract_pdf_text(str(pdf_path))
    # Compare the document data independently of wall-clock timing.
    assert all(page.pop("ocr_duration_ms") > 0 for page in first + second)
    assert first == second
