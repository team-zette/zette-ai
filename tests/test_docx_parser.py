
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