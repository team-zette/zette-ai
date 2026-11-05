from pathlib import Path
from zipfile import BadZipFile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.oxml.ns import qn


def _get_text(paragraph) -> str:
    """w:p 요소 하나에서 텍스트를 추출한다. 탭과 줄바꿈도 유지한다."""
    parts = []

    for node in paragraph.iter():
        if node.tag == qn("w:t"):
            parts.append(node.text or "")
        # w:pPr/w:tabs 안의 w:tab은 탭 정지 위치 설정이므로 제외하고,
        # 실제 탭 문자(w:r 아래의 w:tab)만 반영한다.
        elif node.tag == qn("w:tab") and node.getparent().tag == qn("w:r"):
            parts.append("\t")
        elif node.tag == qn("w:br"):
            parts.append("\n")

    return "".join(parts).strip()


def _get_cell_text(cell) -> str:
    """셀 바로 아래의 문단만 읽는다. 중첩 표의 텍스트는 포함하지 않는다."""
    texts = (_get_text(p) for p in cell.findall(qn("w:p")))
    return " ".join(text for text in texts if text)


def _extract_table(table, location_prefix: str, blocks: list) -> None:
    """표의 각 행을 blocks에 추가한다. 중첩 표는 재귀적으로 처리한다."""
    rows = table.findall(qn("w:tr"))

    for row_index, row in enumerate(rows, start=1):
        values = []
        nested_tables = []

        for cell_index, cell in enumerate(row.findall(qn("w:tc")), start=1):
            values.append(_get_cell_text(cell))

            for nested_index, nested in enumerate(
                cell.findall(qn("w:tbl")), start=1
            ):
                nested_tables.append((
                    f"{location_prefix}_row_{row_index}"
                    f"_cell_{cell_index}_table_{nested_index}",
                    nested,
                ))

        if any(values):
            blocks.append({
                "type": "table_row",
                "text": " | ".join(values),
                "location": f"{location_prefix}_row_{row_index}",
            })

        # 원문 순서를 지키기 위해 해당 행 바로 뒤에 중첩 표를 추가한다.
        for nested_prefix, nested in nested_tables:
            _extract_table(nested, nested_prefix, blocks)


def extract_docx_text(file_path: str) -> dict:
    """DOCX에서 문단과 표의 텍스트를 원문 순서대로 추출한다."""

    path = Path(file_path)

    if not path.is_file():
        raise FileNotFoundError(
            f"파일을 찾을 수 없습니다: {file_path}"
        )

    if path.suffix.lower() != ".docx":
        raise ValueError("DOCX 파일만 지원합니다.")

    try:
        document = Document(str(path))
    except (PackageNotFoundError, BadZipFile) as exc:
        raise ValueError(
            f"DOCX 파일을 읽을 수 없습니다: {exc}"
        ) from exc

    blocks = []
    paragraph_index = 0  # 빈 문단도 세므로 문서 내 실제 문단 순서와 일치한다.
    table_index = 0

    # document.paragraphs / document.tables는 문단과 표의 상대 순서를
    # 알 수 없으므로, body의 자식 요소를 직접 순회한다.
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