"""원문에서 확인되는 일정의 목적을 짧은 한국어 제목으로 표현한다."""

from __future__ import annotations

import re

from ai.schedule_context import clause_containing


_DATE = re.compile(
    r"20\d{2}(?:[.\-/년]\s*\d{1,2}){1,2}(?:일)?|\d{1,2}월\s*\d{1,2}일"
)
_SCHEDULE_MARKER = re.compile(r"기간|마감|기한|까지")
_PURPOSE = (
    (re.compile(r"보완\s*(?:서류|자료|증빙)(?:\s*(?:제출|접수))?"), "보완 서류", 40),
    (re.compile(r"(?:서류|자료|증빙)\s*(?:제출|접수)"), "서류 제출", 30),
    (re.compile(r"(?:신청서|지원서)\s*제출"), "신청서 제출", 30),
    (re.compile(r"(?<![가-힣])(?:신청|접수)(?![가-힣])"), "신청", 10),
    (re.compile(r"(?<![가-힣])모집(?![가-힣])"), "모집", 10),
    (re.compile(r"(?<![가-힣])사업(?![가-힣])"), "사업", 10),
    (re.compile(r"(?<![가-힣])활동(?![가-힣])"), "활동", 10),
)
_SUBJECT = re.compile(
    r"(?:^|[:：\s])(?P<name>[가-힣][가-힣0-9]*(?:\s+[가-힣][가-힣0-9]*){0,2})\s+"
    r"(?:(?:신청서|지원서)\s*제출|"
    r"(?<![가-힣])(?:신청|접수|모집|사업|활동)(?![가-힣])|"
    r"보완\s*서류|서류\s*제출)"
)
_NOISE = re.compile(r"^(?:일정|안내|기간|마감|제출|신청|접수|서류|보완|최종|온라인)$")


def _select_purpose(context: str) -> str | None:
    """일정 표지에 직접 연결된 목적을 문맥으로 선택한다."""
    candidates = []
    for pattern, label, specificity in _PURPOSE:
        for match in pattern.finditer(context):
            after = context[match.end():]
            before = context[:match.start()]
            marker_after = _SCHEDULE_MARKER.match(after.lstrip(" :：-"))
            marker_before = _SCHEDULE_MARKER.search(before[-8:])
            distance = len(after) if marker_after else 0
            score = specificity
            if marker_after:
                score += 100
            elif marker_before:
                score += 40
            candidates.append((score, -distance, match.start(), label))
    return max(candidates)[3] if candidates else None


def _append_title_part(parts: list[str], value: str | None) -> None:
    if not value or any(value == part or value in part.split() for part in parts):
        return
    parts.append(value)


def _remove_purpose_overlap(subject: str | None, purpose: str) -> str | None:
    if not subject:
        return None
    subject_words = subject.split()
    purpose_words = purpose.split()
    for length in range(min(len(subject_words), len(purpose_words)), 0, -1):
        if subject_words[-length:] == purpose_words[:length]:
            subject_words = subject_words[:-length]
            break
    return " ".join(subject_words) or None


def schedule_title(field: str, item: dict, paragraph_text: str | None = None) -> str | None:
    """항목의 근거 절에 일정 목적이 명확할 때만 title을 반환한다."""
    if field not in {"periods", "final_deadlines"} or item.get("item_status") != "present":
        return None
    quote = item.get("evidence_quote")
    if not isinstance(quote, str) or not quote.strip():
        return None
    source = item.get("source_value")
    context = quote
    if isinstance(paragraph_text, str) and quote in paragraph_text:
        fragment = source if isinstance(source, str) and source in paragraph_text else quote
        context = clause_containing(paragraph_text, fragment)
    purpose = _select_purpose(context)
    if purpose is None:
        return None
    if field == "periods" and "마감" in context and "기간" not in context:
        return None
    if field == "final_deadlines" and not re.search(r"마감|기한|까지|제출", context):
        return None
    suffix = "기간" if field == "periods" else "마감"
    subject = None
    clean = _DATE.sub(" ", context)
    for match in _SUBJECT.finditer(clean):
        candidate = match.group("name").strip()
        if not _NOISE.fullmatch(candidate) and not re.search(r"기간|마감|까지", candidate):
            subject = candidate
            break
    if subject is None:
        location = item.get("source_location")
        section = location.get("section") if isinstance(location, dict) else None
        if (
            isinstance(section, str)
            and 2 <= len(section.strip()) <= 25
            and re.search(r"지원|사업|장학금|프로그램", section)
            and not _DATE.search(section)
            and not re.search(r"기간|마감|접수|신청", section)
        ):
            subject = section.strip()
    subject = _remove_purpose_overlap(subject, purpose)
    parts: list[str] = []
    _append_title_part(parts, subject)
    _append_title_part(parts, purpose)
    _append_title_part(parts, suffix)
    return " ".join(parts)
