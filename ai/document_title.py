
import re
from typing import Any


MAX_TITLE_LENGTH = 255

TITLE_PATTERN = re.compile(
    r"공고|안내|모집|채용|선발|신청|접수|"
    r"notice|announcement|recruitment|"
    r"application guide|call for applications",
    re.IGNORECASE,
)

EXCLUDED_PATTERN = re.compile(
    r"^(?:제목\s*[:：]|"
    r"\d+[.)]\s*|"
    r"제\s*\d+\s*[조항]|"
    r"신청\s*자격|지원\s*자격|"
    r"신청\s*기간|접수\s*기간|"
    r"제출\s*서류|신청\s*방법|"
    r"문의\s*처|유의\s*사항)"
)

NOTICE_NUMBER_PATTERN = re.compile(
    r"(?:공고|고시|공문)\s*(?:번호\s*[:：]?\s*)?"
    r"제?\s*\d{4}\s*[-–]\s*\d+\s*호?\s*$"
)

def _clean_title(value: Any) -> str | None:
    if not isinstance(value, str):
        return None

    title = " ".join(value.split())

    if not 4 <= len(title) <= MAX_TITLE_LENGTH:
        return None

    if EXCLUDED_PATTERN.search(title):
        return None

    if NOTICE_NUMBER_PATTERN.search(title):
        return None

    if title.endswith((".", "?", "!", "。")):
        return None

    if re.search(r"https?://|www\.|@", title):
        return None

    return title


def extract_document_title(
    common_document: dict[str, Any],
) -> str | None:
    """원문 구조에서 문서 제목 후보를 보수적으로 추출한다."""

    elements = common_document.get("elements", [])
    file_type = common_document.get("file_type")

    if not isinstance(elements, list):
        return None

    candidates = []

    for element in elements:
        if not isinstance(element, dict):
            continue

        if element.get("parent_id") is not None:
            continue

        if element.get("kind") not in {
            "paragraph", "heading"
        }:
            continue

        text = element.get("text")

        if not isinstance(text, str) or not text.strip():
            continue

        candidates.append(element)

        if len(candidates) >= 8:
            break

    if file_type == "docx":
        for element in candidates[:3]:
            if (
                element.get("kind") == "heading"
                and element.get("heading_level") == 1
            ):
                title = _clean_title(element.get("text"))

                if title and TITLE_PATTERN.search(title):
                    return title

    for element in candidates[:3]:
        spans = element.get("source_spans", [])
        position = (
            spans[0].get("position", {})
            if spans else {}
        )

        if file_type == "pdf":
            if position.get("page") != 1:
                continue

        lines = element["text"].splitlines()

        for line in lines[:2]:
            title = _clean_title(line)

            if title and TITLE_PATTERN.search(title):
                if file_type == "image" and re.match(r"^[!|?\[\]{}]+", title):
                    return None
                return title

    return None
