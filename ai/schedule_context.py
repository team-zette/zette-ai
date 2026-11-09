"""문단의 모집 차수와 제출 의무를 식별해 날짜 충돌 판단에 사용한다.

normalizer(충돌 생성·검증)와 validator(최종 검증)가 반드시 같은 기준을
쓰도록 한 곳에 둔다. 기준을 바꿀 때는 이 파일만 수정한다.
"""

from __future__ import annotations

import re
from typing import Callable, Iterable

# '1차 모집', '[2차 모집]', '3차 접수' 등 단독 제목 문단
ROUND_HEADING = re.compile(r"\s*\[?\s*(\d+)\s*차\s*(?:모집|접수|신청)\s*\]?\s*")

# 같은 제출 의무인지 비교할 때 날짜 부분은 무시한다.
DATE_PATTERN = re.compile(
    r"20\d{2}년\s*\d{1,2}월\s*\d{1,2}일(?:\s*\d{1,2}:\d{2})?"
)

# '본문:', '일정 안내:'처럼 같은 내용을 다른 위치에서 반복할 때 붙는 머리말
LABEL_PREFIX = re.compile(r"^(?:본문|일정\s*안내)\s*:\s*")

EXACT_DATE_TYPES = ("exact_date", "exact_datetime")


def _default_contains(text: str, part: str) -> bool:
    return part in text


def _paragraph_text(paragraphs: list, index) -> str | None:
    if type(index) is not int or not 0 <= index < len(paragraphs):
        return None

    paragraph = paragraphs[index]

    if not isinstance(paragraph, dict):
        return None

    text = paragraph.get("text")
    return text if isinstance(text, str) else None


def recruitment_round(paragraphs: list, index) -> str | None:
    """문단 위치에서 가장 가까운 앞쪽 모집 차수 제목을 찾는다. 없으면 None."""
    if _paragraph_text(paragraphs, index) is None:
        return None

    for i in range(index, -1, -1):
        text = _paragraph_text(paragraphs, i)

        if text is None:
            continue

        match = ROUND_HEADING.fullmatch(text)

        if match:
            return match.group(1)

    return None


def obligation_key(paragraphs: list, index) -> tuple | None:
    """(모집 차수, 날짜를 지운 문장)을 같은 제출 의무의 식별 키로 사용한다."""
    text = _paragraph_text(paragraphs, index)

    if text is None:
        return None

    line = LABEL_PREFIX.sub("", text)
    line = DATE_PATTERN.sub("<DATE>", line)

    return (recruitment_round(paragraphs, index), re.sub(r"\s+", "", line))


def grounded_date_paragraphs(
    paragraphs: list,
    candidates: Iterable,
    contains: Callable[[str, str], bool] = _default_contains,
) -> dict[str, set[int]]:
    """원문에 실제로 존재하는 날짜 후보를 ISO 값 → 등장 문단 번호 집합으로 모은다."""
    result: dict[str, set[int]] = {}

    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue

        location = candidate.get("source_location")
        value = candidate.get("normalized_value")
        source_text = candidate.get("source_text")

        if not isinstance(location, dict) or not isinstance(value, dict):
            continue

        index = location.get("paragraph_index")
        paragraph = _paragraph_text(paragraphs, index)

        if (
            paragraph is None
            or not isinstance(source_text, str)
            or not source_text.strip()
            or not contains(paragraph, source_text)
        ):
            continue

        if value.get("date_type") not in EXACT_DATE_TYPES:
            continue

        for key in ("start_iso", "end_iso"):
            iso = value.get(key)

            if isinstance(iso, str):
                result.setdefault(iso, set()).add(index)

    return result


def classify_conflict_dates(
    paragraphs: list,
    candidates: Iterable,
    item_index,
    values: Iterable[str],
    contains: Callable[[str, str], bool] = _default_contains,
) -> tuple[list[str], list[str]]:
    """충돌 날짜를 검사해 (원문 근거 없음, 다른 제출 의무) 목록을 반환한다.

    각 날짜는 충돌 항목과 같은 모집 차수·같은 제출 의무를 가진 문단의
    날짜 후보로 확인되어야 한다. 두 목록이 모두 비어 있어야 유효한 충돌이다.
    """
    values = list(values)
    date_paragraphs = grounded_date_paragraphs(paragraphs, candidates, contains)
    item_key = obligation_key(paragraphs, item_index)

    missing = [value for value in values if value not in date_paragraphs]

    other_obligation = [
        value
        for value in values
        if value in date_paragraphs
        and (
            item_key is None
            or not any(
                obligation_key(paragraphs, index) == item_key
                for index in date_paragraphs[value]
            )
        )
    ]

    return missing, other_obligation