
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn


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
        blocks = []

        for element in document.element.body.iterchildren():
            if element.tag == qn("w:p"):
                text = "".join(
                    node.text or ""
                    for node in element.iter(qn("w:t"))
                ).strip()

                if text:
                    blocks.append({
                        "type": "paragraph",
                        "text": text,
                        "location": f"paragraph_{len(blocks) + 1}",
                    })

            elif element.tag == qn("w:tbl"):
                rows = element.findall(qn("w:tr"))

                for row_index, row in enumerate(rows, start=1):
                    cells = row.findall(qn("w:tc"))
                    values = []

                    for cell in cells:
                        cell_text = "".join(
                            node.text or ""
                            for node in cell.iter(qn("w:t"))
                        ).strip()
                        values.append(cell_text)

                    if any(values):
                        blocks.append({
                            "type": "table_row",
                            "text": " | ".join(values),
                            "location": (
                                f"table_row_{row_index}"
                            ),
                        })

        return {
            "text": "\n".join(
                block["text"] for block in blocks
            ),
            "blocks": blocks,
        }

    except Exception as exc:
        raise ValueError(
            f"DOCX 파일을 읽을 수 없습니다: {exc}"
        ) from exc
