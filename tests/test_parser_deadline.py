"""문서 파싱/OCR deadline 예산 전파 회귀 테스트."""

from datetime import datetime, timedelta, timezone

import pymupdf
import pytest
from PIL import Image

from parser import document_parser, image_ocr, pdf_parser
from parser.deadline import remaining_seconds
from parser.errors import ParserTimeoutError


def _pdf(path):
    document = pymupdf.open()
    page = document.new_page(width=500, height=300)
    page.insert_text((50, 50), "native text")
    image_path = path.with_suffix(".png")
    image = Image.new("RGB", (120, 60), "white")
    image.putpixel((10, 10), (0, 0, 0))
    image.save(image_path)
    page.insert_image(pymupdf.Rect(50, 100, 250, 200), filename=str(image_path))
    document.save(str(path))
    document.close()
    return path


def test_expired_deadline_stops_parser_before_pdf_extraction(tmp_path, monkeypatch):
    path = tmp_path / "expired.pdf"
    path.write_bytes(b"placeholder")
    called = False

    def forbidden_extract(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("deadline 이후 PDF 추출을 시작하면 안 됩니다.")

    monkeypatch.setattr(document_parser, "extract_pdf_text", forbidden_extract)
    result = document_parser.parse_document(
        str(path),
        deadline_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )

    assert result == {
        "status": "failure",
        "error": {
            "code": "EXECUTION_TIMEOUT",
            "message": "마감시각까지 남은 시간이 부족하여 다음 문서 처리 단계를 시작하지 않았습니다.",
            "reason": "DEADLINE_EXCEEDED",
        },
    }
    assert called is False


def test_expired_deadline_stops_pdf_open_before_direct_extraction(tmp_path, monkeypatch):
    path = tmp_path / "expired-direct.pdf"
    path.write_bytes(b"placeholder")
    called = False

    def forbidden_open(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("deadline 이후 PDF open을 시작하면 안 됩니다.")

    monkeypatch.setattr(pdf_parser.pymupdf, "open", forbidden_open)
    with pytest.raises(ParserTimeoutError):
        pdf_parser.extract_pdf_text(
            str(path),
            deadline_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
    assert called is False


def test_expired_deadline_stops_image_load_before_direct_extraction(tmp_path, monkeypatch):
    path = tmp_path / "expired.png"
    path.write_bytes(b"placeholder")
    called = False

    def forbidden_open(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("deadline 이후 이미지 load를 시작하면 안 됩니다.")

    monkeypatch.setattr(image_ocr.Image, "open", forbidden_open)
    with pytest.raises(ParserTimeoutError):
        image_ocr.extract_image_text(
            str(path),
            deadline_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
    assert called is False


@pytest.mark.parametrize("margin", [-1, True])
def test_return_margin_is_validated_without_deadline(margin):
    with pytest.raises(ValueError):
        remaining_seconds(None, return_margin_sec=margin)


def test_pdf_ocr_receives_remaining_deadline_budget(tmp_path, monkeypatch):
    path = _pdf(tmp_path / "budget.pdf")
    passed_timeouts = []

    monkeypatch.setattr(pdf_parser, "configure_tesseract", lambda: None)

    def fake_ocr(image, psm=3, *, timeout_sec=None):
        passed_timeouts.append(timeout_sec)
        width, height = image.size
        return {
            "text": ["OCR"],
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
    pdf_parser.extract_pdf_text(
        str(path),
        deadline_at=datetime.now(timezone.utc) + timedelta(seconds=30),
        return_margin_sec=1,
    )

    assert len(passed_timeouts) == 2
    assert all(timeout is not None and 0 < timeout < 30 for timeout in passed_timeouts)


def test_pdf_does_not_start_flipped_ocr_after_budget_expires(tmp_path, monkeypatch):
    path = _pdf(tmp_path / "stop-after-first-ocr.pdf")
    ocr_calls = []
    budgets = iter((10.0, 10.0, 10.0, 10.0, ParserTimeoutError("deadline")))

    monkeypatch.setattr(pdf_parser, "configure_tesseract", lambda: None)

    def next_budget(*_args, **_kwargs):
        value = next(budgets)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(pdf_parser, "remaining_seconds", next_budget)

    def fake_ocr(image, psm=3, *, timeout_sec=None):
        ocr_calls.append((psm, timeout_sec))
        width, height = image.size
        return {
            "text": ["OCR"],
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

    with pytest.raises(ParserTimeoutError):
        pdf_parser.extract_pdf_text(
            str(path),
            deadline_at=datetime.now(timezone.utc) + timedelta(seconds=30),
        )

    assert len(ocr_calls) == 1
