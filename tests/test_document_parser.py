"""OCR 실패 분류 회귀 테스트.

실행: python -m pytest tests/test_document_parser.py -v
"""
from pathlib import Path

from PIL import Image
import pytest

from parser import document_parser
from parser.errors import OCRError
from parser import image_ocr
from parser.ocr_layout import Line, image_lines, join_wrapped_lines, reading_order, reconcile_lines
from parser.ocr_regions import Region, choose_region_line, read_region


def test_ocr_table_preserves_row_pairs_with_a_missing_cell():
    def cell(text, x, y):
        return Line(text, (x, y, x + 140, y + 20), 90., (1, 1))

    rows = [cell("신청 자격", 20, 10), cell("매우 긴 오른쪽 조건", 280, 10),
            cell("최종 마감", 20, 37), cell("2027.3.1.", 280, 37),
            cell("오른쪽 셀의 추가 안내 문장", 280, 64)]
    assert reading_order(rows, [220, 220], 500) == rows
    assert join_wrapped_lines(rows) == rows


def test_ocr_wrap_keeps_continuation_but_not_standalone_date():
    lines = [
        Line("서류 제출 안내와 계속 이어지는 긴 원문", (20, 10, 270, 30), 90., (1, 1)),
        Line("계속 이어지는 내용", (20, 33, 180, 53), 90., (1, 1)),
        Line("2027.3.1. 마감", (20, 56, 160, 76), 90., (1, 1)),
    ]
    assert [line.text for line in join_wrapped_lines(lines)] == [
        lines[0].text + "\n" + lines[1].text, lines[2].text,
    ]


@pytest.mark.parametrize("kind,before,after", [
    ("date", "2026.10.1.", "2026.10.7."),
    ("condition", "평점 3.5 이상", "평점 3.9 이상"),
    ("condition", "평점 3.5 이상", "평점 3.5 이하"),
])
def test_region_conflicting_number_or_operator_is_not_chosen(kind, before, after):
    original = Line(before, (10, 10, 150, 35), 62., (1, 1))
    alternate = Line(after, original.bbox, 96., (1, 1))
    assert choose_region_line(original, [alternate], kind) == (original, alternate)
    if before != "평점 3.5 이상" or after != "평점 3.5 이하":
        conflicts = []
        assert reconcile_lines([original], [alternate], conflicts=conflicts) == [original]
        assert conflicts == [(original, alternate)]


def test_region_resize_restores_original_coordinates_and_timeout():
    def ocr(raster, *, psm, timeout_sec):
        assert raster.size == (160, 80)
        assert psm == 11
        assert 0 < timeout_sec <= 1.5
        return {"text": ["조건"], "left": [10], "top": [12], "width": [21],
                "height": [19], "conf": [94]}

    with Image.new("RGB", (400, 200), "white") as image:
        [line] = read_region(image, Region(0, "condition", (40, 25, 120, 65)), ocr, 1.5)
    assert line.bbox == (45, 31, 56, 41)


def test_ocr_does_not_join_two_complete_numeric_conditions_without_a_list_marker():
    lines = [
        Line("한국장학재단 소득분위 6분위 이내 승인자", (20, 10, 270, 30), 90., (1, 1)),
        Line("전체 평균평점 3.8 이상인 자", (20, 33, 180, 53), 90., (1, 1)),
    ]
    assert join_wrapped_lines(lines) == lines


def test_low_confidence_regional_reading_leaves_primary_intact():
    original = Line("평점 3.5 Olat", (20, 10, 140, 35), 60., (1, 1))
    poor = Line("평점 3.5 이상", original.bbox, 45., (1, 1))
    assert choose_region_line(original, [poor], "condition") == (original, None)


def test_ocr_layout_separates_columns_without_reordering_aligned_rows():
    def line(text, x, y):
        return Line(text, (x, y, x + 160, y + 20), 90., (1, 1))

    rows = [line("왼쪽 열 첫 번째 문장입니다", 5, 10), line("오른쪽 열 첫 번째 문장입니다", 300, 10),
            line("왼쪽 열 두 번째 문장입니다", 5, 40), line("오른쪽 열 두 번째 문장입니다", 300, 40)]
    assert reading_order(rows, [235, 235], 500) == rows
    continuation = line("오른쪽 열에서만 문장이 더 이어집니다", 300, 68)
    assert reading_order([*rows, continuation], [235, 235], 500) == [rows[0], rows[2], rows[1], rows[3], continuation]
    assert reading_order([rows[0], rows[2]], [], 500) == [rows[0], rows[2]]


def test_image_ocr_splits_large_line_gaps_without_inventing_text():
    data = {
        "text": ["지원", "자격", "제출", "서류"], "left": [10, 38, 260, 288],
        "top": [10] * 4, "width": [22] * 4, "height": [18] * 4, "conf": [90] * 4,
        "block_num": [1] * 4, "par_num": [1] * 4, "line_num": [1] * 4,
    }
    lines, cuts = image_lines(data, 400, 140)
    assert [line.text for line in lines] == ["지원 자격", "제출 서류"]
    assert [line.bbox for line in lines] == [(10, 10, 60, 28), (260, 10, 310, 28)]
    assert cuts == [160]


def _pdf(tmp_path: Path) -> Path:
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"test fixture: PDF extraction is mocked")
    return path


def test_scanned_pdf_ocr_no_text(tmp_path, monkeypatch):
    path = _pdf(tmp_path)
    monkeypatch.setattr(
        document_parser,
        "extract_pdf_text",
        lambda _: [{"page": 1, "text": "", "blocks": [], "ocr_attempted": True}],
    )
    result = document_parser.parse_document(str(path))
    assert result["status"] == "failure"
    assert result["error"]["code"] == "OCR_FAILED"
    assert result["error"]["reason"] == "OCR_NO_TEXT"


def test_pdf_ocr_oserror_is_ocr_failed(tmp_path, monkeypatch):
    path = _pdf(tmp_path)

    def fail_ocr(_):
        try:
            raise OSError("simulated OCR process failure")
        except OSError as exc:
            raise OCRError("OCR 실행 중 오류가 발생했습니다.") from exc

    monkeypatch.setattr(document_parser, "extract_pdf_text", fail_ocr)
    result = document_parser.parse_document(str(path))
    assert result["status"] == "failure"
    assert result["error"]["code"] == "OCR_FAILED"
    assert result["error"]["reason"] == "OCR_EXECUTION_FAILED"


def test_ocr_image_data_wraps_oserror(monkeypatch):
    def fail_tesseract(*args, **kwargs):
        raise OSError("simulated Tesseract launch failure")

    monkeypatch.setattr(image_ocr.pytesseract, "image_to_data", fail_tesseract)
    with pytest.raises(OCRError) as exc:
        image_ocr.ocr_image_data(object())
    assert exc.value.code == "OCR_FAILED"
    assert exc.value.reason == "OCR_EXECUTION_FAILED"
    assert isinstance(exc.value.__cause__, OSError)


def test_pdf_without_text_or_ocr(tmp_path, monkeypatch):
    path = _pdf(tmp_path)
    monkeypatch.setattr(
        document_parser,
        "extract_pdf_text",
        lambda _: [{"page": 1, "text": "", "blocks": [], "ocr_attempted": False}],
    )
    result = document_parser.parse_document(str(path))
    assert result["status"] == "failure"
    assert result["error"]["code"] == "PARSING_FAILED"
    assert result["error"]["reason"] == "NO_TEXT_FOUND"
