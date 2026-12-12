"""PDF parser regression checks. Run: python -m pytest tests/test_pdf_additional.py -v"""
from pathlib import Path

import pymupdf
import pytest
from PIL import Image, ImageDraw

from extraction import ExtractionInputConfig, adapt_extraction_input
from parser import pdf_parser
from parser.document_parser import parse_document
from parser.pdf_parser import extract_pdf_text
from parser.errors import OCRError
from preprocessing import build_common_document


def test_numeric_conflict_warning_keeps_pdf_parser_payload():
    from parser.pdf_parser import _detect_numeric_conflicts

    native = [{
        'text': 'Deadline 2027', 'bbox': [10, 10, 120, 30],
        'source': 'native',
    }]
    ocr = [{
        'text': 'Deadline 2028', 'bbox': [10, 10, 120, 30],
        'source': 'ocr',
    }]

    assert _detect_numeric_conflicts(native, ocr) == [{
        'type': 'NUMERIC_CONFLICT',
        'native_text': 'Deadline 2027',
        'ocr_text': 'Deadline 2028',
    }]


def test_distinct_dates_survive_full_pdf_extraction(tmp_path):
    pdf_path = tmp_path / 'dates.pdf'
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 80), 'Deadline A: 2027-05-20')
    page.insert_text((72, 120), 'Deadline B: 2028-06-15')
    doc.save(str(pdf_path))
    doc.close()
    result = extract_pdf_text(str(pdf_path))
    text = result[0]['text']
    assert '2027-05-20' in text, text
    assert '2028-06-15' in text, text
    assert result[0]["ocr_attempted"] is False


def test_scan_notice_document_layout_restores_list_evidence():
    sample = Path(__file__).resolve().parents[1] / "samples" / "scanned_test.pdf"
    parsed = parse_document(str(sample))
    assert parsed["status"] == "success"
    [page] = parsed["pages"]
    assert page["ocr_psm"] == 3
    assert page["coordinate_system"]["space"] == "unrotated_page"
    adapted = adapt_extraction_input(
        build_common_document(parsed), document_id="scan-layout",
        config=ExtractionInputConfig(budget=100_000, measure=len, timezone_name="Asia/Seoul"),
    )
    assert adapted.status == "ready"
    paragraphs = adapted.document_input["paragraphs"]
    evidence = next(p for p in paragraphs if "학적부" in "".join(p["text"].split()))
    assert "주민등록등본" in "".join(evidence["text"].split())
    assert evidence["source_location"]["page"] == 1
    assert any(c["normalized_value"]["end_iso"] == "2026-10-01"
               for c in adapted.document_input["date_candidates"] if c["normalized_value"])


def _full_scan_pdf(tmp_path, *, native=False):
    image_path = tmp_path / "scan.png"
    with Image.new("RGB", (320, 200), "white") as image:
        ImageDraw.Draw(image).rectangle((10, 10, 130, 40), fill="black")
        image.save(image_path)
    pdf_path = tmp_path / "scan.pdf"
    with pymupdf.open() as doc:
        for _ in range(2):
            page = doc.new_page(width=320, height=200)
            page.insert_image(page.rect, filename=str(image_path))
            if native:
                page.insert_text((20, 30), "Native label")
        doc.save(pdf_path)
    return pdf_path


def test_multiple_scan_pages_use_bounded_raster_and_preserve_page_positions(tmp_path, monkeypatch):
    calls = []

    def fake_ocr(image, psm=3):
        calls.append((image.size, psm))
        return {"text": ["Scan evidence"], "conf": ["93"], "left": [40], "top": [40],
                "width": [100], "height": [20], "block_num": [1], "par_num": [1], "line_num": [1]}

    monkeypatch.setattr(pdf_parser, "configure_tesseract", lambda: None)
    monkeypatch.setattr(pdf_parser, "ocr_image_data", fake_ocr)
    pages = extract_pdf_text(str(_full_scan_pdf(tmp_path)))
    assert calls == [((640, 400), 3)] * 4
    assert [p["page"] for p in pages] == [1, 2]
    assert all(p["blocks"] == [{"text": "Scan evidence", "bbox": [20, 20, 70, 30], "source": "ocr"}]
               for p in pages)


def test_scan_reading_order_uses_columns_and_maps_flipped_boxes():
    data = {"text": ["첫 번째 왼쪽 조건 안내", "첫 번째 오른쪽 조건 안내",
                     "두 번째 왼쪽 조건 안내", "두 번째 오른쪽 조건 안내", "오른쪽에서만 이어지는 설명 문장"],
            "conf": [90] * 5, "left": [10, 310, 10, 310, 310], "top": [10, 10, 40, 40, 68],
            "width": [145] * 5, "height": [20] * 5, "block_num": [1] * 5, "par_num": [1] * 5,
            "line_num": [1, 1, 2, 2, 3]}
    blocks = pdf_parser._group_lines(
        data, pymupdf.Rect(0, 0, 250, 100), (500, 200), flipped=True, structured=True,
    )
    assert [b["text"] for b in blocks] == [data["text"][i] for i in (0, 2, 1, 3, 4)]
    assert blocks[0]["bbox"] == [172.5, 85, 245, 95]


def test_scan_overlapping_word_boxes_keep_engine_token_order():
    data = {"text": ["주민", "등록", "등본"], "conf": [90] * 3,
            "left": [10, 42, 39], "top": [10] * 3, "width": [25] * 3, "height": [20] * 3,
            "block_num": [1] * 3, "par_num": [1] * 3, "line_num": [1] * 3}
    [block] = pdf_parser._group_lines(data, pymupdf.Rect(0, 0, 100, 50), (200, 100), structured=True)
    assert block["text"] == "주민 등록 등본"


def test_raster_page_low_quality_without_text_keeps_ocr_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_parser, "configure_tesseract", lambda: None)
    monkeypatch.setattr(pdf_parser, "ocr_image_data", lambda _image: {"text": [], "conf": []})
    result = parse_document(str(_full_scan_pdf(tmp_path)))
    assert result["error"]["code"] == "OCR_FAILED"
    assert result["error"]["reason"] == "OCR_NO_TEXT"


def test_image_dominant_mixed_page_keeps_existing_ocr_mode_and_dedup(tmp_path, monkeypatch):
    def fake_ocr(image, psm):
        assert psm == 11
        assert image.size == (960, 600)
        return {"text": ["Native label"], "conf": ["98"], "left": [60], "top": [55],
                "width": [180], "height": [45], "block_num": [1], "par_num": [1], "line_num": [1]}

    monkeypatch.setattr(pdf_parser, "configure_tesseract", lambda: None)
    monkeypatch.setattr(pdf_parser, "ocr_image_data", fake_ocr)
    pages = extract_pdf_text(str(_full_scan_pdf(tmp_path, native=True)))
    assert all([b["source"] for b in p["blocks"]] == ["native"] for p in pages)


@pytest.mark.parametrize('angle', [0, 90, 180, 270])
def test_rotated_ocr_bboxes_are_within_page(tmp_path, angle):
    from PIL import ImageDraw, ImageFont

    font_path = r'C:\Windows\Fonts\arial.ttf'
    try:
        font = ImageFont.truetype(font_path, 42)
    except OSError:
        font = ImageFont.load_default(size=42)

    image_path = tmp_path / 'text.png'
    image = Image.new('RGB', (850, 150), 'white')
    ImageDraw.Draw(image).text((20, 30), 'SUBMIT REPORT 2027', font=font, fill='black')
    image.save(image_path)

    pdf_path = tmp_path / f'rotation_{angle}.pdf'
    doc = pymupdf.open()
    page = doc.new_page(width=1000, height=400)
    page.insert_image(pymupdf.Rect(60, 60, 910, 210), filename=str(image_path))
    page.set_rotation(angle)
    doc.save(str(pdf_path))
    doc.close()

    pages = extract_pdf_text(str(pdf_path))
    assert 'SUBMIT REPORT 2027' in pages[0]['text'], (angle, pages)
    ocr_blocks = [b for b in pages[0]['blocks'] if b['source'] == 'ocr']
    assert ocr_blocks, (angle, pages)
    with pymupdf.open(str(pdf_path)) as reopened:
        rect = reopened[0].cropbox
    for block in ocr_blocks:
        box = pymupdf.Rect(block['bbox'])
        assert not box.is_empty, (angle, box)
        assert box.x0 >= -1 and box.y0 >= -1, (angle, box)
        assert box.x1 <= rect.x1 + 1 and box.y1 <= rect.y1 + 1, (angle, box, rect)


def test_decorative_image_ocr_error_does_not_erase_native_text(tmp_path, monkeypatch):
    from parser import pdf_parser

    image_path = tmp_path / 'decoration.png'
    # Not blank according to contrast check, but contains no text.
    image = Image.new('RGB', (300, 100), 'white')
    for x in range(0, 300, 15):
        for y in range(0, 100, 15):
            image.putpixel((x, y), (0, 0, 0))
    image.save(image_path)

    pdf_path = tmp_path / 'native_and_decoration.pdf'
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), 'Submit report by 2027-05-20')
    page.insert_image(pymupdf.Rect(72, 120, 372, 220), filename=str(image_path))
    doc.save(str(pdf_path))
    doc.close()

    # Fail at OCR execution after Tesseract configuration; this is intentional.
    monkeypatch.setattr(pdf_parser, 'configure_tesseract', lambda: None)

    def fail_ocr(_image):
        raise OCRError('Simulated OCR failure', reason='OCR_EXECUTION_FAILED')

    monkeypatch.setattr(pdf_parser, 'ocr_image_data', fail_ocr)
    result = extract_pdf_text(str(pdf_path))
    assert 'Submit report by 2027-05-20' in result[0]['text'], result
    assert result[0]["ocr_warnings"][0]["type"] == "PARTIAL_OCR_FAILURE"
    adapted = adapt_extraction_input(
        build_common_document({"status": "success", "file_type": "pdf", "pages": result}),
        document_id="mixed-partial", config=ExtractionInputConfig(budget=100_000, measure=len),
    )
    assert adapted.status == "failure"
    assert adapted.trace["incompleteness_reasons"] == ["partial_ocr_contract_not_enabled"]
