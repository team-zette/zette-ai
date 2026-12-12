"""Explicit Korean schedule labels, without assigning dates across clauses."""

import re

from extraction.date_rules import EXPRESSION


LABELS = {
    "application": ("모집기간", "접수기간", "신청기간", "지원접수", "신청접수"),
    "activity": ("활동기간", "사업기간", "교육기간", "운영기간", "지원사업기간"),
    "event": ("결과발표", "합격자발표", "선정결과발표", "교육시작", "활동시작", "전체오리엔테이션",
              "오리엔테이션", "수강신청및멘토링신청"),
}


def schedule_label(text):
    label = re.sub(r"\s+", "", text).strip("*•·ㆍ@※:-：")
    return next((kind for kind, labels in LABELS.items() if label in labels), None)


def labeled_date(text):
    """Return a label and range shape only when both are in a simple local expression."""
    for match in EXPRESSION.finditer(text):
        kind = schedule_label(text[:match.start()])
        suffix = text[match.end():].strip(" .。")
        allowed_suffix = (
            not suffix
            or re.fullmatch(r"[（(]\s*(?:예정|잠정)\s*[）)]", suffix)
        )
        if kind and allowed_suffix:
            return kind, bool(match["join"] and match["right"])
    return None, False
