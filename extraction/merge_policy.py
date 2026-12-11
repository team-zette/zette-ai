"""결정론적 결합에서 공유하는 날짜 후보 정책과 판정 코드."""

from __future__ import annotations

from enum import Enum


class DateCandidatePolicy(str, Enum):
    """날짜 후보가 Gemini 정규화에 미치는 강도."""

    STRICT = "STRICT"
    REVIEW_FIRST = "REVIEW_FIRST"
    MODEL_ONLY = "MODEL_ONLY"


class MergeDecisionCode(str, Enum):
    """규칙 후보와 Gemini 값의 결합 판정."""

    RULE_GEMINI_AGREEMENT = "RULE_GEMINI_AGREEMENT"
    GEMINI_CONTEXT_SELECTION = "GEMINI_CONTEXT_SELECTION"
    GEMINI_ONLY_DIRECT_EVIDENCE = "GEMINI_ONLY_DIRECT_EVIDENCE"
    NO_EXTRACTED_VALUE = "NO_EXTRACTED_VALUE"
    NORMALIZATION_UNRESOLVED = "NORMALIZATION_UNRESOLVED"
    SOURCE_CONFLICT = "SOURCE_CONFLICT"
