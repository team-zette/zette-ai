"""OCR 실패 분류 회귀 테스트.

실행: python -m pytest tests/test_document_parser.py -v
"""
from pathlib import Path

import pytest

from parser import document_parser
from parser.errors import OCRError
from parser import image_ocr
from parser.ocr_layout import Line, image_lines, reading_order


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
