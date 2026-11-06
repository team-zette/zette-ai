from pathlib import Path
from zipfile import BadZipFile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.oxml.ns import qn
from lxml import etree

from parser.errors import ParserError


def _get_text(paragraph) -> str:
    """w:p 요소에서 텍스트를 추출하고 탭과 줄바꿈을 유지한다."""
    parts = []
    for node in paragraph.iter():
        if node.tag == qn("w:t"):
            parts.append(node.text or "")
        elif (
            node.tag == qn("w:tab")
            and node.getparent() is not None
            and node.getparent().tag == qn("w:r")
        ):
            parts.append("\t")
        elif node.tag == qn("w:br"):
            parts.append("\n")
    return "".join(parts).strip()


def _extract_row(row, location_prefix: str, row_index: int, blocks: list) -> None:
    """행 안의 문단과 중첩 표를 실제 작성 순서대로 추출한다."""
    base = f"{location_prefix}_row_{row_index}"
    segment = []
    emitted = 0

    def flush() -> None:
        nonlocal emitted
        if any(segment):
            location = base if emitted == 0 else f"{base}_cont_{emitted}"
            blocks.append({
                "type": "table_row",
                "text": " | ".join(segment),
                "location": location,
            })
            emitted += 1
        segment.clear()

    for cell_index, cell in enumerate(row.findall(qn("w:tc")), start=1):
        texts = []
        nested_count = 0
        for child in cell.iterchildren():
            if child.tag == qn("w:p"):
                text = _get_text(child)
                if text:
                    texts.append(text)
            elif child.tag == qn("w:tbl"):
                nested_count += 1
                segment.append(" ".join(texts))
                texts = []
                flush()
                _extract_table(
                    child,
                    f"{base}_cell_{cell_index}_table_{nested_count}",
                    blocks,
                )
        if texts or nested_count == 0:
            segment.append(" ".join(texts))
    flush()


def _extract_table(table, location_prefix: str, blocks: list) -> None:
    """표의 행을 순서대로 처리하고 중첩 표는 재귀적으로 추출한다."""
    for row_index, row in enumerate(table.findall(qn("w:tr")), start=1):
        _extract_row(row, location_prefix, row_index, blocks)


def extract_docx_text(file_path: str) -> dict:
    """DOCX에서 문단과 표의 텍스트를 원문 순서대로 추출한다."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"파일을 찾을 수 없습니다: {file_path}")
    if path.suffix.lower() != ".docx":
        raise ParserError("DOCX 파일만 지원합니다.")

    try:
        document = Document(str(path))
    except (
        PackageNotFoundError,
        BadZipFile,
        KeyError,
        etree.XMLSyntaxError,
    ) as exc:
        raise ParserError(
            "DOCX 파일이 손상되었거나 읽을 수 없습니다.",
            reason="CORRUPTED_FILE",
        ) from exc
    except OSError as exc:
        raise ParserError(
            "DOCX 파일을 읽을 수 없습니다.",
            reason="FILE_READ_ERROR",
        ) from exc

    blocks = []
    paragraph_index = 0
    table_index = 0
    for element in document.element.body.iterchildren():
        if element.tag == qn("w:p"):
            paragraph_index += 1
            text = _get_text(element)
            if text:
                blocks.append({
                    "type": "paragraph",
                    "text": text,
                    "location": f"paragraph_{paragraph_index}",
                })
        elif element.tag == qn("w:tbl"):
            table_index += 1
            _extract_table(element, f"table_{table_index}", blocks)

    return {
        "text": "\n".join(block["text"] for block in blocks),
        "blocks": blocks,
    }
