
from typing import Any


def build_document_statistics(
    parsed: dict[str, Any],
    document_input: dict[str, Any],
) -> dict[str, int | None]:
    """기존 파싱 및 전처리 결과에서 문서 분석 통계를 집계한다."""

    file_type = parsed.get("file_type")

    statistics: dict[str, int | None] = {
        "page_count": None,
        "table_count": None,
        "paragraph_count": None,
        "ocr_page_count": None,
    }

    if parsed.get("status") != "success":
        return statistics

    paragraphs = document_input.get("paragraphs")

    if isinstance(paragraphs, list):
        statistics["paragraph_count"] = len(paragraphs)

    if file_type == "pdf":
        pages = parsed.get("pages")

        if isinstance(pages, list) and all(
            isinstance(page, dict) for page in pages
        ):
            statistics["page_count"] = len(pages)

            if all(
                type(page.get("ocr_attempted")) is bool
                for page in pages
            ):
                statistics["ocr_page_count"] = sum(
                    page["ocr_attempted"] is True
                    for page in pages
                )

    elif file_type == "docx":
        result = parsed.get("result", {})
        nodes = result.get("structure_nodes")

        if isinstance(nodes, list) and all(
            isinstance(node, dict) and "kind" in node
            for node in nodes
        ):
            statistics["table_count"] = sum(
                node["kind"] == "table"
                for node in nodes
            )

        statistics["ocr_page_count"] = 0

    elif file_type == "hwp":
        statistics["ocr_page_count"] = 0

    elif file_type == "image":
        statistics["page_count"] = 1
        statistics["ocr_page_count"] = 1

    return statistics