"""PDF parser regression checks. Run: python -m pytest tests/test_pdf_additional.py -v"""
import pymupdf
import pytest
from PIL import Image

from parser.pdf_parser import extract_pdf_text
from parser.errors import OCRError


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
