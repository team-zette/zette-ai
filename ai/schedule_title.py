"""원문에서 확인되는 일정의 목적을 짧은 한국어 제목으로 표현한다."""

from __future__ import annotations

import re

from ai.schedule_context import clause_containing


_DATE = re.compile(
    r"20\d{2}(?:[.\-/년]\s*\d{1,2}){1,2}(?:일)?|\d{1,2}월\s*\d{1,2}일"
)
_PURPOSE = (
    (re.compile(r"보완\s*(?:서류|자료|증빙)"), "보완 서류"),
    (re.compile(r"(?:서류|자료|증빙)\s*(?:제출|접수)"), "서류 제출"),
    (re.compile(r"(?:신청서|지원서)\s*제출"), "신청서 제출"),
    (re.compile(r"(?:장학금\s*)?(?:신청|접수)"), "신청"),
    (re.compile(r"모집"), "모집"),
    (re.compile(r"사업"), "사업"),
    (re.compile(r"활동"), "활동"),
)
_SUBJECT = re.compile(
    r"(?:^|[:：\s])(?P<name>[가-힣][가-힣0-9]*(?:\s+[가-힣][가-힣0-9]*){0,2})\s+"
    r"(?:신청|접수|모집|사업|활동|보완\s*서류|서류\s*제출)"
)
_NOISE = re.compile(r"^(?:일정|안내|기간|마감|제출|신청|접수|서류|보완|최종|온라인)$")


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
    purpose = next((label for pattern, label in _PURPOSE if pattern.search(context)), None)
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
    parts = [part for part in (subject, purpose, suffix) if part]
    return " ".join(parts)
