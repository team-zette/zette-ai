
from zipfile import ZipFile

import pytest
from docx import Document
from docx.oxml import OxmlElement

from parser.docx_parser import extract_docx_text
from parser.errors import ParserError


def test_normal_docx(tmp_path):
    path = tmp_path / "normal.docx"

    doc = Document()
    doc.add_paragraph("Submit report by 2027-05-20")
    doc.save(path)

    result = extract_docx_text(str(path))

    assert "2027-05-20" in result["text"]
    assert result["blocks"][0]["type"] == "paragraph"


def test_invalid_zip_structure(tmp_path):
    path = tmp_path / "invalid.docx"

    with ZipFile(path, "w") as archive:
        archive.writestr("random.txt", "not a DOCX")

    with pytest.raises(ParserError) as exc:
        extract_docx_text(str(path))

    assert exc.value.code == "PARSING_FAILED"
    assert exc.value.reason == "CORRUPTED_FILE"


def test_corrupted_document_xml(tmp_path):
    path = tmp_path / "corrupted.docx"

    doc = Document()
    doc.add_paragraph("Original text")
    doc.save(path)

    with ZipFile(path, "r") as archive:
        contents = {
            name: archive.read(name)
            for name in archive.namelist()
        }

    contents["word/document.xml"] = (
        b"<w:document><broken>"
    )

    with ZipFile(path, "w") as archive:
        for name, content in contents.items():
            archive.writestr(name, content)

    with pytest.raises(ParserError) as exc:
        extract_docx_text(str(path))

    assert exc.value.reason == "CORRUPTED_FILE"


def test_oserror_is_file_read_error(tmp_path, monkeypatch):
    import parser.docx_parser as docx_parser

    path = tmp_path / "unreadable.docx"
    path.write_bytes(b"placeholder")

    def raise_oserror(_path):
        raise OSError("Simulated read failure")

    monkeypatch.setattr(
        docx_parser,
        "Document",
        raise_oserror,
    )

    with pytest.raises(ParserError) as exc:
        extract_docx_text(str(path))

    assert exc.value.code == "PARSING_FAILED"
    assert exc.value.reason == "FILE_READ_ERROR"


def test_nested_table_order(tmp_path):
    path = tmp_path / "nested.docx"

    doc = Document()
    outer = doc.add_table(rows=1, cols=1)
    cell = outer.cell(0, 0)

    cell.paragraphs[0].text = "BEFORE"

    nested = cell.add_table(rows=1, cols=1)
    nested.cell(0, 0).text = "INNER"

    after = OxmlElement("w:p")
    cell._tc.append(after)

    from docx.text.paragraph import Paragraph

    Paragraph(after, cell).text = "AFTER"

    doc.save(path)

    result = extract_docx_text(str(path))
    text = result["text"]

    assert "BEFORE" in text
    assert "INNER" in text
    assert "AFTER" in text

    assert (
        text.index("BEFORE")
        < text.index("INNER")
        < text.index("AFTER")
    )

def _wrap_in_content_control(node):
    control = OxmlElement("w:sdt")
    content = OxmlElement("w:sdtContent")
    control.append(content)
    node.addprevious(control)
    content.append(node)


def test_content_controls_keep_body_row_cell_and_inline_text(tmp_path):
    document = Document()
    _wrap_in_content_control(document.add_paragraph("First")._p)
    table = document.add_table(rows=1, cols=1)
    cell = table.cell(0, 0)
    run = cell.paragraphs[0].add_run("Submit consent when applicable")
    _wrap_in_content_control(run._r)
    _wrap_in_content_control(cell.paragraphs[0]._p)
    _wrap_in_content_control(cell._tc)
    _wrap_in_content_control(table.rows[0]._tr)
    _wrap_in_content_control(table._tbl)
    document.add_paragraph("Last")
    path = tmp_path / "controls.docx"
    document.save(path)

    result = extract_docx_text(str(path))

    assert result["text"].splitlines() == ["First", "Submit consent when applicable", "Last"]
    assert [n["text"] for n in result["structure_nodes"] if n["text"]] == result["text"].splitlines()
    assert next(n["grid"] for n in result["structure_nodes"] if n["kind"] == "cell") == {
        "row": 0, "column": 0, "row_span": 1, "column_span": 1,
    }


def test_linked_header_footer_are_emitted_once_with_part_locations(tmp_path):
    from docx.enum.section import WD_HEADER_FOOTER, WD_SECTION
    from docx.opc.constants import RELATIONSHIP_TYPE
    from docx.oxml.ns import qn

    document = Document()
    section = document.sections[0]
    section.header.paragraphs[0].text = "Contact address"
    section.footer.paragraphs[0].text = "Postal submission policy"
    document.add_paragraph("Application")
    linked = document.add_section(WD_SECTION.NEW_PAGE)
    assert linked.header.is_linked_to_previous and linked.footer.is_linked_to_previous
    # The same physical header is explicitly referenced again as well.
    original_ref = document.sections[0]._sectPr.find(qn("w:headerReference"))
    linked._sectPr.add_headerReference(WD_HEADER_FOOTER.PRIMARY, original_ref.get(qn("r:id")))
    external_id = document.part.relate_to(
        "https://invalid.example/footer.xml", RELATIONSHIP_TYPE.FOOTER, is_external=True,
    )
    linked._sectPr.add_footerReference(WD_HEADER_FOOTER.PRIMARY, external_id)
    path = tmp_path / "sections.docx"
    document.save(path)

    result = extract_docx_text(str(path))

    assert result["text"].splitlines() == ["Application", "Contact address", "Postal submission policy"]
    located = {n["text"]: n["section"] for n in result["structure_nodes"] if n["text"]}
    assert located == {
        "Application": None,
        "Contact address": "/word/header1.xml",
        "Postal submission policy": "/word/footer1.xml",
    }


def test_textbox_keeps_own_paragraphs_and_ignores_unselected_alternatives(tmp_path):
    from lxml import etree

    document = Document()
    host = document.add_paragraph("Body heading")
    pict = OxmlElement("w:pict")
    host.add_run()._r.append(pict)
    shape = etree.SubElement(pict, "{urn:schemas-microsoft-com:vml}shape")
    vml_textbox = etree.SubElement(shape, "{urn:schemas-microsoft-com:vml}textbox")
    textbox = OxmlElement("w:txbxContent")
    vml_textbox.append(textbox)
    from docx.text.paragraph import Paragraph

    for text in ("Alternative A", "Alternative B if eligible"):
        element = OxmlElement("w:p")
        textbox.append(element)
        Paragraph(element, host).text = text
    alternate = etree.SubElement(
        host.add_run()._r,
        "{http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent",
    )
    hidden = OxmlElement("w:t")
    hidden.text = "Unconfirmed alternate branch"
    alternate.append(hidden)
    document.add_paragraph("After")
    path = tmp_path / "boxes.docx"
    document.save(path)

    result = extract_docx_text(str(path))

    assert result["text"].splitlines() == [
        "Body heading", "Alternative A", "Alternative B if eligible", "After",
    ]
    texts = [n for n in result["structure_nodes"] if n["text"]]
    assert [n["text"] for n in texts] == result["text"].splitlines()
    assert len({n["paragraph_index"] for n in texts}) == 4


def test_merged_cell_context_reaches_compact_input_and_grounding(tmp_path):
    import json

    from ai.gemini_input import serialize_gemini_input
    from extraction import (
        ExtractionInputConfig, adapt_extraction_input, restore_extraction_sources,
    )
    from parser.document_parser import parse_document
    from preprocessing import build_common_document

    document = Document()
    table = document.add_table(rows=2, cols=3)
    table.cell(0, 0).merge(table.cell(1, 1)).text = "Required only for prior recipients"
    table.cell(0, 2).text = "Consent form"
    table.cell(1, 2).text = "Alternative certificate"
    path = tmp_path / "merged.docx"
    document.save(path)

    parsed = parse_document(str(path))
    common = build_common_document(parsed)
    merged = next(n for n in common["elements"] if n.get("text") == "Required only for prior recipients")
    position = merged["source_spans"][0]["position"]
    assert (position["table_index"], position["cell"], position["page"]) == (0, "A1:B2", None)
    assert parsed["result"]["text"].count(merged["text"]) == 1

    adapted = adapt_extraction_input(common, document_id="test", config=ExtractionInputConfig(
        budget=10000, measure=len, timezone_name="Asia/Seoul",
    ))
    wire = json.loads(serialize_gemini_input(adapted.document_input, adapted=True, mode="compact"))
    assert {p["text"]: p["source_location"]["cell"] for p in wire["paragraphs"]} == {
        merged["text"]: "A1:B2", "Consent form": "C1", "Alternative certificate": "C2",
    }

    paragraph = next(p for p in adapted.document_input["paragraphs"] if p["text"] == merged["text"])
    response = {"fields": {"eligibility_conditions": [{
        "item_status": "present",
        "source_value": merged["text"],
        "evidence_quote": merged["text"],
        "source_location": paragraph["source_location"],
        "review_reasons": [],
        "review_note": None,
    }]}}
    restored = restore_extraction_sources(response, adapted)["fields"]["eligibility_conditions"][0]
    assert restored["evidence_quote"] == merged["text"]
    assert restored["source_location"]["cell"] == "A1:B2"


def test_malformed_vertical_merge_keeps_distinct_continuation_text(tmp_path):
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    document = Document()
    table = document.add_table(rows=2, cols=1)
    table.cell(0, 0).merge(table.cell(1, 0)).text = "First condition"
    tc = table.rows[1]._tr.find(qn("w:tc"))
    Paragraph(tc.find(qn("w:p")), table).text = "Distinct continuation"
    path = tmp_path / "conflict.docx"
    document.save(path)

    result = extract_docx_text(str(path))

    assert result["text"].splitlines() == ["First condition", "Distinct continuation"]
    assert all(n["grid"] is None for n in result["structure_nodes"] if n["kind"] == "cell")
