"""OCR 실패 분류 회귀 테스트.

실행: python -m pytest tests/test_document_parser.py -v
"""
from pathlib import Path

import pytest

from parser import document_parser
from parser.errors import OCRError
from parser import image_ocr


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
