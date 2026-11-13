"""합성 파일과 파서 출력으로 구조 변환 및 기존 호출 호환성을 확인한다."""
from copy import deepcopy
import json
from pathlib import Path
import struct
from unittest.mock import patch

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
import pymupdf
import pytest
from PIL import Image, ImageDraw

from parser.document_parser import parse_document
from parser.docx_parser import _get_text, _extract_table
from preprocessing import build_common_document, chunk_document, clean_document


def position(element):
    return element["source_spans"][0]["position"]


def assert_structure(document):
    ids = set()
    for element in document["elements"]:
        assert element["parent_id"] is None or element["parent_id"] in ids
        assert element["element_id"] not in ids
        ids.add(element["element_id"])
        span = element["source_spans"][0]
        text = element["text"]
        assert span["text_range"] == (
            None if text is None else {"start": 0, "end": len(text)})
        assert set(span["position"]) == {
            "surface_id", "page", "section", "paragraph_index", "table_index",
            "cell", "region", "note"}


def test_docx_nested_merged_empty_and_legacy(tmp_path):
    doc = Document()
    doc.add_heading("합성 제목", level=2)
    doc.add_paragraph("  본문\t😀\n끝  ")
    table = doc.add_table(rows=3, cols=3)
    table.cell(0, 0).merge(table.cell(1, 1)).text = "병합"
    cell = table.cell(2, 0)
    cell.paragraphs[0].text = "이전"
    cell.add_table(rows=1, cols=1).cell(0, 0).text = "내부 | 원문"
    cell.add_paragraph("이후")
    doc.add_paragraph("마지막")
    path = tmp_path / "synthetic.docx"
    doc.save(path)
    parsed = parse_document(str(path))
    assert parsed["status"] == "success"
    # 기존 행 문자열·위치·본문은 예전 추출 경로와 동일하다.
    legacy = []
    pi = ti = 0
    for child in doc.element.body:
        if child.tag == qn("w:p"):
            pi += 1
            text = _get_text(child)
            if text:
                legacy.append({"type": "paragraph", "text": text,
                               "location": f"paragraph_{pi}"})
        elif child.tag == qn("w:tbl"):
            ti += 1
            _extract_table(child, f"table_{ti}", legacy)
    assert parsed["result"]["blocks"] == legacy
    assert parsed["result"]["text"] == "\n".join(b["text"] for b in legacy)
    before = deepcopy(parsed)
    output = build_common_document(parsed)
    assert parsed == before
    assert_structure(output)
    elements = output["elements"]
    assert elements[0]["kind"] == "heading"
    assert elements[0]["heading_level"] == 2
    assert elements[1]["text"] == "  본문\t😀\n끝  "
    cells = [e for e in elements if e["kind"] == "cell"]
    assert cells[0]["grid"] == {
        "row": 0, "column": 0, "row_span": 2, "column_span": 2}
    assert position(cells[0])["cell"] == "A1:B2"
    assert len(cells) == 7  # 6 outer anchors + one nested cell
    assert any(e["text"] == "" for e in cells)
    texts = [e["text"] for e in elements]
    assert texts.index("이전") < texts.index("내부 | 원문") < texts.index("이후")
    assert all(position(e)["page"] is None for e in elements)
    output["elements"][0]["text"] = "changed"
    assert parsed == before


def test_docx_unconfirmed_grid_preserves_content(tmp_path):
    doc = Document()
    table = doc.add_table(rows=2, cols=1)
    table.cell(0, 0).text = "첫째"
    table.cell(1, 0).text = "고아 병합"
    merge = OxmlElement("w:vMerge")
    table.cell(1, 0)._tc.get_or_add_tcPr().append(merge)
    path = tmp_path / "unknown.docx"
    doc.save(path)
    output = build_common_document(parse_document(str(path)))
    assert all(e["grid"] is None for e in output["elements"])
    assert "고아 병합" in [e["text"] for e in output["elements"]]


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_pdf_mixed_rotated_coordinates(tmp_path, monkeypatch, angle):
    from parser import pdf_parser
    monkeypatch.setattr(pdf_parser, "configure_tesseract", lambda: None)
    def ocr(image, psm=3):
        return {"text": ["합성 OCR"], "conf": [99], "left": [0], "top": [0],
                "width": [image.width], "height": [image.height],
                "block_num": [1], "par_num": [1], "line_num": [1]}
    monkeypatch.setattr(pdf_parser, "ocr_image_data", ocr)
    image_path = tmp_path / "image.png"
    image = Image.new("RGB", (80, 40), "white")
    ImageDraw.Draw(image).rectangle((5, 5, 70, 30), fill="black")
    image.save(image_path)
    path = tmp_path / "mixed.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=600, height=400)
        page.insert_text((40, 40), "Synthetic native")
        page.insert_image(pymupdf.Rect(300, 100, 380, 140), filename=str(image_path))
        page.set_rotation(angle)
        doc.save(path)
    parsed = parse_document(str(path))
    output = build_common_document(parsed)
    assert_structure(output)
    assert output["surfaces"][0]["width"] == 600
    assert output["surfaces"][0]["height"] == 400
    assert output["order_status"] == "unknown"
    elements = output["elements"]
    assert [e["text"] for e in elements] == [b["text"] for b in parsed["pages"][0]["blocks"]]
    ocr_element = next(e for e in elements if e["source_spans"][0]["extraction_method"] == "ocr")
    assert position(ocr_element)["region"] == {"x": 300, "y": 100, "width": 80, "height": 40}
    assert all(position(e)["page"] == 1 for e in elements)


def test_image_original_pixels(tmp_path, monkeypatch):
    from parser import image_ocr
    monkeypatch.setattr(image_ocr, "configure_tesseract", lambda: None)
    monkeypatch.setattr(image_ocr, "ocr_image_data", lambda image: {
        "text": ["합성"], "left": [5], "top": [6],
        "width": [20], "height": [10], "conf": [99]})
    path = tmp_path / "synthetic.png"
    Image.new("RGB", (100, 80)).save(path)
    parsed = parse_document(str(path))
    assert parsed["result"]["page"] == 1
    output = build_common_document(parsed)
    assert_structure(output)
    assert output["surfaces"][0]["unit"] == "pixel"
    assert output["surfaces"][0]["page"] is None
    assert position(output["elements"][0])["page"] is None
    assert position(output["elements"][0])["region"]["x"] == 5


def test_pdf_ocr_warnings_preserve_pages_and_source_refs():
    parsed = {
        "status": "success",
        "file_type": "pdf",
        "pages": [
            {
                "page": 1,
                "coordinate_system": {
                    "width": 600, "height": 800,
                    "unit": "point", "space": "unrotated_page",
                },
                "blocks": [
                    {"text": "마감일 2027", "bbox": [40, 40, 180, 60],
                     "source": "native"},
                    {"text": "마감일 2028", "bbox": [40, 40, 180, 60],
                     "source": "ocr"},
                ],
                "ocr_warnings": [{
                    "type": "NUMERIC_CONFLICT",
                    "native_text": "마감일 2027",
                    "ocr_text": "마감일 2028",
                }],
            },
            {
                "page": 2,
                "coordinate_system": {
                    "width": 600, "height": 800,
                    "unit": "point", "space": "unrotated_page",
                },
                "blocks": [{"text": "기존 텍스트", "bbox": [40, 40, 120, 60],
                            "source": "native"}],
                "ocr_warnings": [{
                    "type": "PARTIAL_OCR_FAILURE",
                    "message": "이미지 OCR에 실패해 일부 텍스트가 누락될 수 있습니다.",
                }],
            },
        ],
    }
    before = deepcopy(parsed)

    output = build_common_document(parsed)

    assert parsed == before
    assert output["ocr_warnings"] == [
        {
            "type": "NUMERIC_CONFLICT",
            "native_text": "마감일 2027",
            "ocr_text": "마감일 2028",
            "page": 1,
            "source_refs": [
                "pages[0].blocks[0]", "pages[0].blocks[1]"],
        },
        {
            "type": "PARTIAL_OCR_FAILURE",
            "message": "이미지 OCR에 실패해 일부 텍스트가 누락될 수 있습니다.",
            "page": 2,
            "source_refs": ["pages[1]"],
        },
    ]

    cleaned = clean_document(output, document_id="synthetic-pdf")
    chunked = chunk_document(cleaned, budget=1000, measure=len)
    assert cleaned["document"]["ocr_warnings"] == output["ocr_warnings"]
    assert chunked["document"]["ocr_warnings"] == output["ocr_warnings"]


def test_hwp_section_records(tmp_path):
    from io import BytesIO
    def record(text):
        data = text.encode("utf-16-le")
        return struct.pack("<I", 67 | (len(data) << 20)) + data
    header = b"HWP Document File" + bytes(20)
    streams = {"FileHeader": header,
               "Section0": record("첫째 😀") + record("") + record("셋째"),
               "Section2": record("다른 절")}
    class Ole:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def listdir(self): return [["BodyText", "Section2"], ["BodyText", "Section0"]]
        def openstream(self, path):
            return BytesIO(streams[path[-1] if isinstance(path, list) else path])
    path = tmp_path / "synthetic.hwp"
    path.write_bytes(b"synthetic stream provider")
    with patch("parser.hwp_parser.olefile.isOleFile", return_value=True), patch(
            "parser.hwp_parser.olefile.OleFileIO", return_value=Ole()):
        parsed = parse_document(str(path))
    output = build_common_document(parsed)
    assert_structure(output)
    assert [position(e)["section"] for e in output["elements"]] == ["Section0", "Section0", "Section2"]
    assert [position(e)["paragraph_index"] for e in output["elements"]] == [0, 2, 0]
    assert all(position(e)["page"] is None for e in output["elements"])


@pytest.mark.parametrize("box", [[-1, 0, 4, 5], [0, 0, 101, 5], [0, 0, float('nan'), 5]])
def test_invalid_region_is_not_invented(box):
    parsed = {"status": "success", "file_type": "image", "result": {
        "coordinate_system": {"width": 100, "height": 100, "unit": "pixel", "space": "original_image"},
        "blocks": [{"text": "원문", "bbox": box}]}}
    output = build_common_document(parsed)
    assert position(output["elements"][0])["region"] is None
    assert position(output["elements"][0])["note"]


def test_legacy_and_failure(tmp_path):
    failure = parse_document(str(tmp_path / "missing.pdf"))
    assert build_common_document(failure) == failure
    assert build_common_document(failure) is not failure
    for file_type in ("pdf", "image", "docx", "hwp"):
        data = {"text": "  원문\n😀�", "blocks": [{"text": "  원문\n😀�"}]}
        parsed = {"status": "success", "file_type": file_type}
        parsed.update({"pages": [data]} if file_type == "pdf" else {"result": data})
        output = build_common_document(parsed)
        assert_structure(output)
        assert output["elements"][0]["text"] == data["text"]
        assert output["surfaces"] == []
        assert "ocr_warnings" not in output
        assert position(output["elements"][0])["page"] is None
    parsed = {"status": "success", "file_type": "docx", "result": {
        "blocks": [{"type": "table_row", "location": "table_1_row_1", "text": "A | B"}]}}
    output = build_common_document(parsed)
    assert len(output["elements"]) == 1
    assert output["elements"][0]["kind"] == "paragraph"


def test_public_examples():
    path = Path(__file__).resolve().parents[1] / "docs/examples/parser_document_structures.json"
    for case in json.loads(path.read_text()):
        assert build_common_document(case["input"]) == case["output"]
        assert_structure(case["output"])


def test_docx_namespace_prefix_and_covered_paragraph_number(tmp_path):
    from zipfile import ZipFile

    doc = Document()
    table = doc.add_table(rows=2, cols=1)
    table.cell(0, 0).merge(table.cell(1, 0)).text = "병합"
    doc.add_paragraph("after")
    path = tmp_path / "prefix.docx"
    doc.save(path)
    with ZipFile(path) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    files["word/document.xml"] = files["word/document.xml"].replace(
        b"w:", b"x:").replace(b"xmlns:w=", b"xmlns:x=")
    with ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    parsed = parse_document(str(path))
    assert parsed["status"] == "success"
    output = build_common_document(parsed)
    after = next(e for e in output["elements"] if e["text"] == "after")
    assert position(after)["paragraph_index"] == 2
    assert len([e for e in output["elements"] if e["kind"] == "cell"]) == 1
