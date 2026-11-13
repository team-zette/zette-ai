"""원문의 서류 제출 의무 표현을 판단한다.

normalizer(정규화), validator(최종 검증), gemini_extractor(인용 복구)가
같은 기준으로 '제출 의무를 부정하는 표현'을 판단하도록 한 곳에 둔다.
"""

from __future__ import annotations

import re

from ai.schedule_context import clause_at

# '아니다'의 활용형: 아니(요), 아닙(니다), 아님, 아닌
_NOT = r"아(?:니|닙|님|닌)"

# 제출 의무를 부정하거나 면제하는 표현
NEGATED_OBLIGATION = re.compile(
    "|".join((
        r"제출\s*하?지\s*않(?:아도|으셔도|아야)",
        r"제출\s*할\s*필요\s*(?:가|는)?\s*없",
        r"제출\s*(?:해야|하여야)\s*하는\s*(?:서류|대상|것)\s*(?:은|는|이|가)?\s*" + _NOT,
        r"제출\s*(?:대상|의무)\s*(?:이|가|은|는)?\s*" + _NOT,
        r"필수\s*(?:서류|제출|사항)?\s*(?:이|가|은|는)?\s*" + _NOT,
        r"제출\s*(?:불필요|면제|생략)",
        r"(?:생략|면제)\s*(?:할\s*수\s*있|됩니다|가능)",
    ))
)

# 제출 의무를 긍정하는 표현 (부정 표현과 함께 있으면 의무로 보지 않는다)
POSITIVE_OBLIGATION = re.compile(r"제출\s*(?:해야|하여야)|제출\s*필수|필수\s*제출")


def _name_clauses(text: str, name: str) -> list[str]:
    """서류명이 등장하는 모든 절. 서류명이 없으면 text 전체를 하나의 절로 본다."""
    clauses = [
        clause_at(text, match.start(), match.end())
        for match in re.finditer(re.escape(name), text)
    ] if name else []

    return clauses or [text]


def contradicts_required(text: str, name: str) -> bool:
    """서류명이 등장하는 절에 제출 의무를 부정하는 표현이 있으면 True.

    '신분증은 제출해야 하고, 통장사본은 제출하지 않아도 됩니다.'에서
    신분증은 False, 통장사본은 True다.
    """
    if not isinstance(text, str):
        return False

    name = name.strip() if isinstance(name, str) else ""

    return any(NEGATED_OBLIGATION.search(clause) for clause in _name_clauses(text, name))


def supports_required(text: str, name: str) -> bool:
    """서류명이 등장하는 절이 제출 의무를 긍정하고 부정하지 않으면 True."""
    if not isinstance(text, str):
        return False

    name = name.strip() if isinstance(name, str) else ""
    clauses = _name_clauses(text, name)

    return (
        any(POSITIVE_OBLIGATION.search(clause) for clause in clauses)
        and not any(NEGATED_OBLIGATION.search(clause) for clause in clauses)
    )