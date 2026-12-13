"""Gemini 중간 추출 JSON을 최종 answer_key 스키마로 변환한다.

- 원문 근거가 없는 의미 정보는 추측하지 않는다.
- 명확하게 식별 가능한 표현만 스키마 허용값으로 변환한다.
- 비어 있는 필드 []는 not_found 항목으로 변환한다.
- 날짜 후보와 일치하는 경우 후보의 시간대 정보를 활용한다.
- 마감일과 실행사항의 연결은 최종 ID가 정해진 뒤 Python이 보완한다.
- 최종 결과는 별도의 스키마/grounding/lint 검증을 거쳐야 한다.
"""

from __future__ import annotations

import json
import logging
import re
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit

from ai.extraction_errors import EvidenceDiagnostic, ExtractionInputError, OutputValidationError
from ai.document_obligation import contradicts_required, supports_required
from ai.schedule_context import (
    classify_conflict_dates,
    input_paragraph_index,
    item_obligation_key,
    obligation_key,
    referenced_paragraphs,
)
from ai.text_utils import EvidenceMatch, contains_text, locate_text, resolve_evidence_quote
from ai.date_value_utils import canonical_iso, iso_equal, range_end_value, deadline_boundary_pair
from ai.schedule_title import schedule_title
from extraction.merge_policy import DateCandidatePolicy


logger = logging.getLogger(__name__)


# =========================================================
# 1. 필드 정의
# =========================================================

FIELDS = (
    "eligibility_conditions",
    "periods",
    "final_deadlines",
    "required_documents",
    "application_methods",
    "required_actions",
)

PREFIXES = (
    "EL",
    "PER",
    "DL",
    "DOC",
    "MET",
    "ACT",
)


# =========================================================
# 2. 기본값
# =========================================================

DEFAULTS = {
    "eligibility_conditions": {
        "unit": None,
        "condition": None,
        "exceptions": [],
    },
    "periods": {
        "timezone": None,
        "conflict_values": [],
        "notes": None,
        "relative_to_event": None,
        "offset_value": None,
        "offset_unit": None,
        "boundary": None,
    },
    "final_deadlines": {
        "timezone": None,
        "conflict_values": [],
        "notes": None,
        "relative_to_event": None,
        "offset_value": None,
        "offset_unit": None,
        "boundary": None,
    },
    "required_documents": {
        "condition": None,
        "alternative_group_id": None,
        "alternative_set_operator": None,
        "alternative_bundle_id": None,
        "bundle_operator": None,
        "alternative_clause_id": None,
        "clause_operator": None,
        "accepted_formats": [],
        "preferred_format": None,
        "document_medium": [],
        "issuer": None,
        "recency_requirement": None,
    },
    "application_methods": {
        "endpoint": None,
        "actor": None,
        "prohibited_channels": [],
        "notes": None,
    },
    "required_actions": {
        "actor": None,
        "due_date": None,
        "mandatory": None,
        "condition": None,
        "dependency_item_ids": [],
        "notes": None,
    },
}

REQUIRED_MEANING = {
    "eligibility_conditions": (
        "subject",
        "attribute",
        "comparator",
        "value",
    ),
    "periods": (
        "date_type",
        "start_iso",
        "end_iso",
        "precision",
    ),
    "final_deadlines": (
        "date_type",
        "start_iso",
        "end_iso",
        "precision",
    ),
    "required_documents": (
        "name",
        "requiredness",
    ),
    "application_methods": (
        "channel",
    ),
    "required_actions": (
        "action",
        "timing_relation",
    ),
}

DATE_DEFAULTS = DEFAULTS["final_deadlines"]

# Gemini 표현과 최종 스키마 표현 간의 명확한 매핑
COMPARATOR_ALIASES = {
    "equal": "equals",
    ">=": "at_least",
    "greater_than_or_equal": "at_least",
    "gte": "at_least",
    "<=": "at_most",
    "less_than_or_equal": "at_most",
    "less_or_equal": "at_most",
}

ALLOWED_CHANNELS = {
    "online",
    "visit",
    "mail",
    "email",
    "fax",
    "mobile_app",
    "other",
    "unknown",
}

# 한글·표기 차이만 있는 명확한 동의어. 목록에 없으면 추측하지 않는다.
CHANNEL_ALIASES = {
    "방문": "visit",
    "방문 접수": "visit",
    "방문접수": "visit",
    "우편": "mail",
    "우편 접수": "mail",
    "우편접수": "mail",
    "이메일": "email",
    "전자우편": "email",
    "e-mail": "email",
    "팩스": "fax",
    "모바일 앱": "mobile_app",
    "모바일앱": "mobile_app",
    "앱": "mobile_app",
}

ALLOWED_TIMING_RELATIONS = {
    "before_application",
    "during_application",
    "after_submission",
    "after_selection",
    "recurring",
    "conditional",
    "unknown",
}

# unknown 이외의 시간 관계는 인용문에 근거 표현이 있어야 한다.
# 근거가 없으면 unknown으로 낮춘다. (휴리스틱이므로 문서를 늘리며 보완한다.)
TIMING_EVIDENCE = {
    "before_application": (
        r"신청\s*(전|이전)(에는|에|까지|엔)?(?![가-힣])|신청하기\s*전"
    ),
    # 프롬프트 규칙: 신청서를 제출하는 행동은 during_application으로 분류한다.
    "during_application": (
        r"신청\s*(기간|시)(?![가-힣])|접수\s*기간\s*(내|중)"
        r"|신청서(를|을)?\s*제출"
    ),
    "after_submission": r"(제출|접수|신청)\s*(후|이후)(?![가-힣])",
    "after_selection": (
        r"(선정|선발|합격)\s*(결과\s*)?(통보\s*)?(후|이후)(?![가-힣])"
    ),
    "recurring": r"매\s*(일|주|월|분기|년)|정기",
    "conditional": r"(경우|때에는|시에는)(?![가-힣])",
}

URL_PATTERN = re.compile(
    r"https?://[^\s<>\]\)\"']+",
    re.IGNORECASE,
)


# =========================================================
# 3. 날짜 정규화
# =========================================================

def _allowed_keys(field: str) -> set[str]:
    """필드의 normalized_value에 허용되는 속성 (결과 스키마와 동일)."""
    return set(REQUIRED_MEANING[field]) | set(DEFAULTS[field])


def _fill_defaults(value: dict, defaults: dict) -> dict:
    """빠진 선택 속성에 기본값을 채운다.

    배열 속성에 null이 들어오면 '해당 없음'이므로 빈 배열로 바꾼다.
    (스키마는 배열 속성에 null을 허용하지 않는다.)
    """
    for key, default in defaults.items():
        if key not in value:
            value[key] = deepcopy(default)
        elif value[key] is None and isinstance(default, list):
            value[key] = []

    return value


def _drop_unknown_keys(value: dict, allowed: set[str], label: str) -> dict:
    """스키마에 없는 속성을 처리한다.

    값이 null이면 정보가 없으므로 제거한다.
    값이 있으면 다른 속성에 들어가야 할 정보일 수 있으므로
    버리지 않고 어떤 속성인지 밝혀 실패한다.
    """
    unknown = [key for key in value if key not in allowed]

    for key in unknown:
        if value[key] is None:
            value.pop(key)
            logger.info("%s: 스키마에 없는 null 속성 제거", label)

    remaining = sorted(key for key in value if key not in allowed)

    if remaining:
        raise OutputValidationError(
            f"{label}: 스키마에 없는 속성이 있습니다: {remaining}. "
            f"허용 속성: {sorted(allowed)}",
            reason="UNEXPECTED_FIELD",
        )

    return value


def _normalize_date(value: Any, label: str) -> dict:
    """날짜 필수 속성을 확인하고 기본값을 채운다.

    시간대는 ISO 오프셋만으로 지역을 추측하지 않는다.
    날짜 후보 매칭 단계에서 근거가 확인되면 보완한다.
    """
    if not isinstance(value, dict):
        raise OutputValidationError(
            f"{label}: 날짜 정규화 값은 객체여야 합니다.",
            reason="INVALID_DATE_VALUE",
        )

    value = deepcopy(value)

    for key in (
        "date_type",
        "start_iso",
        "end_iso",
        "precision",
    ):
        if key not in value:
            raise OutputValidationError(
                f"{label}: 날짜의 {key}가 없습니다. "
                "추측하지 않습니다.",
                reason="MISSING_DATE_KEY",
            )

    # conflict의 날짜는 아래에서 후보를 대조해 충돌 목록으로 구성한다.
    # 여기서는 임의로 단일 날짜를 확정하지 않는다.
    if value.get("date_type") == "conflict":
        value["start_iso"] = None
        value["end_iso"] = None

    date_type = value["date_type"]
    start_iso = value["start_iso"]
    end_iso = value["end_iso"]

    if date_type in {"exact_datetime", "date_range", "open_ended"} and value.get("precision") == "minute":
        boundaries = [item for item in (start_iso, end_iso) if isinstance(item, str)]
        if any(
            re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:?\d{2})", item) is None
            for item in boundaries
        ):
            # Keep the directly grounded date candidate reviewable when its
            # datetime lacks an explicit offset; never publish it as a valid
            # minute-precision value or infer a timezone from the locale.
            value["date_type"] = "ambiguous"
            value["start_iso"] = None
            value["end_iso"] = None
            value["timezone"] = None
            value["precision"] = "unknown"
            date_type = value["date_type"]

    if date_type in ("exact_date", "exact_datetime"):
        if start_iso is None and end_iso is None:
            raise OutputValidationError(
                f"{label}: {date_type}인데 ISO 날짜가 없습니다. "
                "연도 등 필수 정보가 부족하면 "
                "insufficient_evidence와 "
                "normalized_value=null을 사용해야 합니다.",
                reason="EXACT_DATE_WITHOUT_ISO",
            )

    _fill_defaults(value, DATE_DEFAULTS)

    return _drop_unknown_keys(value, _allowed_keys("final_deadlines"), label)


# =========================================================
# 4. 날짜 후보와 일치시키기
# =========================================================

def _candidate_input_indices(
    candidate: dict,
    location: dict,
    paragraphs: list,
) -> tuple[int, ...]:
    indices = candidate.get("input_indices")
    if isinstance(indices, list) and indices and all(type(index) is int for index in indices):
        selected = tuple(dict.fromkeys(indices))
        verify_original_location = True
    else:
        index = candidate.get("input_index")
        verify_original_location = type(index) is int
        if not verify_original_location:
            index = location.get("paragraph_index")
        selected = (index,) if type(index) is int else ()
    if not verify_original_location:
        return selected
    return tuple(
        index
        for index in selected
        if 0 <= index < len(paragraphs)
        and isinstance(paragraphs[index], dict)
        and paragraphs[index].get("source_location") == location
    )


def _align_date_with_candidates(
    value: dict,
    evidence_quote: str,
    paragraph_index: int,
    document_input: dict,
    label: str,
    referenced: tuple | list = (),
    policy: DateCandidatePolicy = DateCandidatePolicy.STRICT,
    allow_deadline_boundary: bool = False,
) -> dict:
    """날짜와 원문 위치가 일치하는 후보의 시간대를 사용한다.

    후보와 날짜의 핵심 값이 모두 일치할 때만 보완한다.
    일치하지 않는 날짜를 임의로 변경하지 않는다.

    referenced: 항목 문단이 '아래 일정 항목을 따릅니다'처럼 명시적으로
    참조하는 다른 문단. 그 문단에 실제로 있는 후보도 근거로 인정한다.
    """
    value = deepcopy(value)

    if policy == DateCandidatePolicy.MODEL_ONLY:
        return value

    candidates = document_input.get("date_candidates", [])

    if not isinstance(candidates, list):
        raise ExtractionInputError(
            f"{label}: date_candidates는 배열이어야 합니다.",
            reason="INVALID_DATE_CANDIDATES",
        )

    located_candidate = False
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue

        location = candidate.get("source_location", {})

        if not isinstance(location, dict):
            continue

        paragraphs = document_input.get("paragraphs", [])
        candidate_indices = _candidate_input_indices(candidate, location, paragraphs)
        source_text = candidate.get("source_text", "")

        if not isinstance(source_text, str) or not source_text:
            continue

        if paragraph_index in candidate_indices:
            # 같은 문단: 후보 원문과 인용문이 겹쳐야 한다.
            if (
                source_text not in evidence_quote
                and evidence_quote not in source_text
            ):
                continue

        elif any(candidate_index in referenced for candidate_index in candidate_indices):
            # 명시적으로 참조한 문단: 후보 원문이 그 문단에 실제로 있어야 한다.
            referenced_text = (
                paragraphs[candidate_index].get("text", "")
                for candidate_index in candidate_indices
                if candidate_index in referenced
                and 0 <= candidate_index < len(paragraphs)
                and isinstance(paragraphs[candidate_index], dict)
            )

            if not any(source_text in text for text in referenced_text):
                continue

        else:
            continue

        located_candidate = True

        expected = candidate.get("normalized_value", {})

        if not isinstance(expected, dict):
            continue

        if (policy == DateCandidatePolicy.REVIEW_FIRST and allow_deadline_boundary
                and value.get("date_type") != "date_range"
                and source_text in evidence_quote):
            expected = range_end_value(expected)

        regular_match = (
            iso_equal(value.get("start_iso"), expected.get("start_iso"))
            and iso_equal(value.get("end_iso"), expected.get("end_iso"))
            and value.get("precision") == expected.get("precision")
            and (
            value.get("date_type") == expected.get("date_type")
            or (
                expected.get("date_type") == "exact_date"
                and value.get("date_type") == "time_unspecified"
            )
            )
        )
        deadline_boundary_match = (
            policy == DateCandidatePolicy.REVIEW_FIRST
            and allow_deadline_boundary
            and expected.get("date_type") == "open_ended"
            and expected.get("start_iso") is None
            and isinstance(expected.get("end_iso"), str)
            and value.get("date_type") in {"exact_date", "exact_datetime", "time_unspecified"}
            and iso_equal(value.get("start_iso"), expected.get("end_iso"))
            and iso_equal(value.get("end_iso"), expected.get("end_iso"))
            and value.get("precision") == expected.get("precision")
        )
        if not (regular_match or deadline_boundary_match):
            continue

        # 상대적 마감일의 누락된 세부 정보를 날짜 후보로 보완
        if value.get("date_type") == "relative_deadline":
            relative_keys = (
                "relative_to_event",
                "offset_value",
                "offset_unit",
                "boundary",
            )

            for key in relative_keys:
                candidate_value = expected.get(key)
                current_value = value.get(key)

                # 후보에도 정보가 없으면 임의로 생성하지 않는다.
                if candidate_value is None:
                    continue

                # Gemini가 해당 정보를 누락한 경우에만 보완한다.
                if current_value is None:
                    value[key] = deepcopy(candidate_value)

                # Gemini와 후보의 값이 다르면 임의로 덮어쓰지 않는다.
                elif current_value != candidate_value:
                    raise OutputValidationError(
                        f"{label}: 상대적 마감일의 {key} 값이 "
                        "날짜 후보와 일치하지 않습니다. "
                        f"추출={current_value!r}, "
                        f"후보={candidate_value!r}",
                        reason="RELATIVE_DEADLINE_MISMATCH",
                    )

        candidate_timezone = expected.get("timezone")
        current_timezone = value.get("timezone")

        if candidate_timezone is not None:
            if current_timezone is None:
                value["timezone"] = candidate_timezone

            elif current_timezone != candidate_timezone:
                raise OutputValidationError(
                    f"{label}: 추출 시간대와 날짜 후보 시간대가 "
                    "서로 다릅니다. "
                    f"추출={current_timezone!r}, "
                    f"후보={candidate_timezone!r}",
                    reason="TIMEZONE_MISMATCH",
                )

        return value

    # conflict는 여러 날짜를 포함하므로 별도의 충돌 검증 로직에서 처리한다.
    if value.get("date_type") == "conflict":
        return value

    if policy == DateCandidatePolicy.REVIEW_FIRST and (
        not located_candidate or value.get("date_type") == "ambiguous"
    ):
        return value

    # 일반 날짜는 검증된 후보가 없으면 확정할 수 없다.
    raise OutputValidationError(
        f"{label}: 추출 날짜와 일치하는 검증된 날짜 후보가 없습니다.",
        reason="UNVERIFIED_DATE_CANDIDATE",
    )


# =========================================================
# 5. 신청 방법 정규화
# =========================================================

def _normalize_application_method(
    value: dict,
    label: str,
) -> dict:
    """신청 채널을 스키마 허용값으로 변환한다."""
    channel = value.get("channel")

    if not isinstance(channel, str):
        raise OutputValidationError(
            f"{label}: channel은 문자열이어야 합니다.",
            reason="INVALID_CHANNEL",
        )

    channel = channel.strip()
    lowered = channel.lower()

    if lowered in ALLOWED_CHANNELS:
        value["channel"] = lowered
        return value

    # 표기만 다른 명확한 동의어
    if lowered in CHANNEL_ALIASES:
        value["channel"] = CHANNEL_ALIASES[lowered]
        return value

    urls = URL_PATTERN.findall(channel)

    online_keywords = (
        "온라인",
        "online",
        "웹사이트",
        "홈페이지",
    )

    has_online_keyword = any(
        keyword in lowered
        for keyword in online_keywords
    )

    if has_online_keyword:
        if len(urls) > 1:
            raise OutputValidationError(
                f"{label}: URL이 여러 개라 "
                "신청 endpoint를 확정할 수 없습니다.",
                reason="AMBIGUOUS_ENDPOINT",
            )

        if urls:
            url = urls[0].rstrip(".,;")

            parsed = urlsplit(url)

            if (
                parsed.scheme not in ("http", "https")
                or not parsed.netloc
            ):
                raise OutputValidationError(
                    f"{label}: 올바르지 않은 URL입니다.",
                    reason="INVALID_URL",
                )

            existing_endpoint = value.get("endpoint")

            if existing_endpoint not in (None, url):
                raise OutputValidationError(
                    f"{label}: channel의 URL과 "
                    "endpoint가 서로 다릅니다.",
                    reason="ENDPOINT_MISMATCH",
                )

            value["endpoint"] = url

        value["channel"] = "online"
        return value

    raise OutputValidationError(
        f"{label}: 허용되지 않은 channel 값: "
        f"{channel!r}",
        reason="INVALID_CHANNEL",
    )


# =========================================================
# 6. 실행사항 시간 관계 정규화
# =========================================================

def _normalize_timing_relation(
    value: dict,
    label: str,
    evidence_quote: str,
) -> dict:
    """원문 근거가 확인되는 시간 관계만 유지한다."""
    timing = value.get("timing_relation")

    if timing in ALLOWED_TIMING_RELATIONS:
        pattern = TIMING_EVIDENCE.get(timing)

        # 근거 표현이 인용문에 없으면 추측하지 않고 unknown으로 낮춘다.
        if pattern and not re.search(pattern, evidence_quote):
            logger.info(
                "%s: timing_relation=%s의 근거 표현이 없어 unknown으로 변경",
                label,
                timing,
            )
            value["timing_relation"] = "unknown"

        return value

    if timing == "after":
        selection_patterns = (
            r"선정\s*통보\s*후",
            r"선정\s*후",
            r"선발\s*후",
            r"선발\s*통보\s*후",
            r"선정\s*결과\s*통보\s*후",
        )

        if any(
            re.search(pattern, evidence_quote)
            for pattern in selection_patterns
        ):
            value["timing_relation"] = "after_selection"
            return value

        raise OutputValidationError(
            f"{label}: timing_relation='after'이지만 "
            "선정 이후라는 원문 근거가 없습니다.",
            reason="UNSUPPORTED_TIMING_RELATION",
        )

    raise OutputValidationError(
        f"{label}: 허용되지 않은 timing_relation 값: "
        f"{timing!r}",
        reason="INVALID_TIMING_RELATION",
    )


# =========================================================
# 7. 필드별 normalized_value 변환
# =========================================================

def _normalize_value(
    field: str,
    value: Any,
    label: str,
    evidence_quote: str,
) -> dict:
    if not isinstance(value, dict):
        raise OutputValidationError(
            f"{label}: present 항목의 "
            "normalized_value는 객체여야 합니다.",
            reason="INVALID_NORMALIZED_VALUE",
        )

    value = deepcopy(value)

    for key in REQUIRED_MEANING[field]:
        if key not in value:
            raise OutputValidationError(
                f"{label}: 의미 속성 {key} 누락. "
                "추측하지 않습니다.",
                reason="MISSING_MEANING_KEY",
            )

    _fill_defaults(value, DEFAULTS[field])

    value = _drop_unknown_keys(value, _allowed_keys(field), label)

    # 자격 조건 비교 연산자 정규화
    if field == "eligibility_conditions":
        comparator = value.get("comparator")

        if comparator in COMPARATOR_ALIASES:
            value["comparator"] = COMPARATOR_ALIASES[comparator]

    if field in ("periods", "final_deadlines"):
        value = _normalize_date(value, label)

    elif field == "application_methods":
        value = _normalize_application_method(
            value,
            label,
        )

    elif field == "required_actions":
        value = _normalize_timing_relation(
            value,
            label,
            evidence_quote,
        )

        if value["due_date"] is not None:
            value["due_date"] = _normalize_date(
                value["due_date"],
                label + ".due_date",
            )

    return value


# =========================================================
# 8. 문서 전체 범위 위치 정보
# =========================================================

def _document_scope() -> dict:
    return {
        "locator_type": "document_scope",
        "page": None,
        "section": None,
        "paragraph_index": None,
        "table_index": None,
        "cell": None,
        "image_region": None,
        "locator_text": None,
        "location_note": (
            "입력 문서 전체에서 해당 항목을 찾지 못함"
        ),
    }


def _coverage_is_partial(document_input: dict) -> bool:
    coverage = document_input.get("coverage")
    return isinstance(coverage, dict) and coverage.get("status") == "partial"


def _warnings_for_paragraph(document_input: dict, index: int) -> list[dict]:
    """해당 원문 문단에 실제로 연결된 OCR 경고만 반환한다."""
    coverage = document_input.get("coverage")
    warnings = coverage.get("warning_links", []) if isinstance(coverage, dict) else []
    if not isinstance(warnings, list):
        return []
    return [
        warning
        for warning in warnings
        if isinstance(warning, dict)
        and index in warning.get("paragraph_indices", [])
        and warning.get("link_status") == "linked"
    ]


def _unverified_item(prefix: str, note: str) -> dict:
    """불완전한 분석 범위에서는 부재를 주장하지 않는 빈 항목을 만든다."""
    return {
        "item_id": f"{prefix}-001",
        "item_status": "unverified",
        "source_value": None,
        "normalized_value": None,
        "evidence_quote": None,
        "source_location": _document_scope(),
        "review_required": True,
        "review_reasons": ["incomplete_coverage"],
        "review_note": note,
    }


# =========================================================
# 9. 마감일과 실행사항 연결
# =========================================================

# 실행사항의 due_date로 마감 항목을 보완할 수 있는 날짜 유형
# (ambiguous·conflict는 별도의 검토·충돌 처리가 필요하므로 보완하지 않는다.)
COMPLETABLE_DATE_TYPES = {
    "exact_date",
    "exact_datetime",
    "time_unspecified",
    "relative_deadline",
}

DATE_IDENTITY_KEYS = (
    "date_type",
    "start_iso",
    "end_iso",
    "timezone",
    "precision",
    "relative_to_event",
    "offset_value",
    "offset_unit",
    "boundary",
)


def _conflict_signature(value: Any) -> tuple[str, ...] | None:
    """충돌값을 ISO 의미 집합으로 비교하기 위한 안정적인 서명."""
    if not isinstance(value, dict) or value.get("date_type") != "conflict":
        return None
    values = value.get("conflict_values")
    if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
        return None
    signature = tuple(sorted({canonical_iso(item) for item in values}))
    return signature if len(signature) >= 2 else None


def _same_date(first: Any, second: Any) -> bool:
    """두 날짜 정규화 값이 같은 날짜를 가리키는지 확인한다."""
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False

    if first.get("date_type") == "conflict" or second.get("date_type") == "conflict":
        if first.get("date_type") != second.get("date_type"):
            return False
        first_signature = _conflict_signature(first)
        if first_signature is None or first_signature != _conflict_signature(second):
            return False

    return all(
        iso_equal(first.get(key), second.get(key))
        if key in {"start_iso", "end_iso"}
        else first.get(key) == second.get(key)
        for key in DATE_IDENTITY_KEYS
    )


def _same_deadline(first, second):
    """Compare deadline boundaries without relaxing general date identity."""
    first, second = deadline_boundary_pair(first, second)
    return _same_date(first, second)


# 서류명으로 보지 않는 일반 표현 (구체적인 서류명이 없으므로 보완하지 않는다)
GENERIC_DOCUMENT_NAMES = {
    "서류", "관련 서류", "구비서류", "구비 서류", "제출 서류", "제출서류",
    "증빙", "관련 증빙", "증빙서류", "증빙 서류", "자료", "관련 자료", "최종",
}

# '신청서 제출', '신청서를 제출', '신청서 제출하기'에서 서류명을 꺼낸다.
ACTION_SUBMIT = re.compile(r"^(?P<name>.+?)\s*(?:을|를)?\s*제출(?:하기)?$")

# 서류가 여러 개 묶인 행동은 하나의 서류명으로 보지 않는다.
# ('신청서 및 추천서', '신청서, 추천서', '신청서와 추천서')
MULTI_DOCUMENT = re.compile(r"\s(?:및|또는|혹은)\s|[,·/]|(?:와|과)\s")

DOCUMENT_NAME_MAX_LENGTH = 20


def _document_name_from_action(action: dict) -> str | None:
    """실행사항의 행동에서 제출 대상 서류명을 꺼낸다. 확실하지 않으면 None.

    행동이 '<서류명> 제출' 형태이고, 서류명이 실행사항 인용문에 그대로 있으며,
    여러 서류의 묶음이나 일반 표현이 아닐 때만 서류명으로 인정한다.
    """
    normalized = action.get("normalized_value")
    action_text = normalized.get("action") if isinstance(normalized, dict) else None

    if not isinstance(action_text, str):
        return None

    match = ACTION_SUBMIT.match(action_text.strip())

    if not match:
        return None

    name = match.group("name").strip()
    quote = action.get("evidence_quote") or ""

    if (
        not name
        or len(name) > DOCUMENT_NAME_MAX_LENGTH
        or re.search(r"\d", name)
        or name in GENERIC_DOCUMENT_NAMES
        or MULTI_DOCUMENT.search(name)
        or locate_text(quote, name) is None
    ):
        return None

    return name


def _complete_documents_from_actions(
    output: dict,
    paragraphs: list,
    source_trace: dict[str, int] | None = None,
) -> None:
    """서류 제출 행동은 있는데 그 서류 항목이 없으면 보완한다. (3차 리뷰)

    모델이 required_actions에는 '신청서 제출'을 넣고 required_documents는
    빈 배열로 두는 경우가 있다. 행동에서 서류명을 확실히 꺼낼 수 있고,
    서류명이 원문 인용에 그대로 있으며, 같은 이름의 서류 항목이 문서 어디에도
    없을 때만 보완한다. 자동 보완 사실은 검토 사유로 남긴다.

    requiredness는 서류명이 나오는 절이 제출 의무를 긍정하면 required,
    판단할 수 없으면 unknown이다. 의무를 부정하는 절이면 보완하지 않는다.
    """
    from ai.source_qualifiers import submission_form_context

    fields = output["fields"]
    existing = [
        item for item in fields["required_documents"]
        if item["item_status"] != "not_found"
    ]
    known_names = {
        key for key in (_document_key(item) for item in existing) if key
    }
    added = []

    for action in fields["required_actions"]:
        if action["item_status"] != "present":
            continue

        name = _document_name_from_action(action)

        if name is None or name in known_names:
            continue

        if name == "신청서":
            forms = [item for item in existing if (_document_key(item) or "").endswith("신청서")]
            if len(forms) == 1:
                form = forms[0]
                value = form.get("normalized_value") or {}
                title = value.get("name") or ""
                if (form["item_status"] == "present" and title.endswith("장학금 신청서")
                        and value.get("requiredness") == "required"
                        and not value.get("condition") and not value.get("alternative_group_id")
                        and locate_text(form.get("evidence_quote"), title) is not None):
                    continue

        paragraph_index = (
            source_trace.get(action["item_id"])
            if source_trace is not None
            else None
        )

        if paragraph_index is None:
            paragraph_index = _paragraph_of(action, paragraphs)
        if paragraph_index is None:
            continue
        context = submission_form_context(paragraphs, paragraph_index, action.get("evidence_quote"))
        if context is not None and name == context[0]:
            form_index, form_name = context[1]
            matches = [
                item for item in existing
                if item["item_status"] == "present"
                and (item.get("normalized_value") or {}).get("name") == form_name
                and _paragraph_of(item, paragraphs, source_trace) == form_index
            ]
            if len(matches) == 1:
                continue
        paragraph_text = (
            paragraphs[paragraph_index]["text"]
            if isinstance(paragraph_index, int) and 0 <= paragraph_index < len(paragraphs)
            else ""
        )

        if contradicts_required(paragraph_text, name):
            continue

        requiredness = (
            "required" if supports_required(paragraph_text, name) else "unknown"
        )
        normalized = _fill_defaults(
            {"name": name, "requiredness": requiredness},
            DEFAULTS["required_documents"],
        )

        added.append({
            "item_id": None,
            "item_status": "present",
            "source_value": action["evidence_quote"],
            "normalized_value": normalized,
            "evidence_quote": action["evidence_quote"],
            "source_location": deepcopy(action["source_location"]),
            "review_required": True,
            "review_reasons": ["normalization_uncertain"],
            "review_note": (
                "실행사항의 제출 행동을 근거로 서류 항목을 자동으로 보완함. "
                "서류명과 필수 여부가 맞는지 확인이 필요함."
            ),
        })
        known_names.add(name)
        logger.info(
            "실행사항 행동으로 서류 항목 보완 (paragraph_index=%s)",
            paragraph_index,
        )

    if not added:
        return

    for number, item in enumerate(added, start=len(existing) + 1):
        item["item_id"] = f"DOC-{number:03d}"

    # 서류가 하나도 없어서 not_found만 있던 경우에는 not_found를 대체한다.
    fields["required_documents"] = existing + added


def _deduplicate_documents(output: dict, source_trace: dict | None) -> None:
    """Remove only identical obligations at the same verified input occurrence."""
    if source_trace is None:
        return
    documents = output["fields"]["required_documents"]
    kept = []
    seen = set()
    for item in documents:
        item_id = item["item_id"]
        index = source_trace.get(item_id)
        if item["item_status"] == "present" and index is not None:
            key = (index, item["evidence_quote"], json.dumps(
                {key: value for key, value in item.items() if key != "item_id"}, sort_keys=True,
            ))
            if key in seen:
                source_trace.pop(item_id)
                continue
            seen.add(key)
        kept.append(item)
    output["fields"]["required_documents"] = kept


def _complete_deadlines_from_actions(
    output: dict,
    paragraphs: list,
    source_trace: dict[str, int] | None = None,
    removed_deadline_sources: frozenset[int] = frozenset(),
    date_candidates: tuple | list = (),
) -> None:
    """실행사항의 due_date가 있는데 그 문단에 마감 항목이 없으면 보완한다.

    due_date는 이미 실행사항 문단의 날짜 후보와 대조를 통과한 값이다.
    원문 근거가 있는 기한을 모델이 마감 목록에서 빠뜨린 경우이므로
    같은 인용문으로 마감 항목을 만들고, 자동 보완 사실을 검토 사유로 남긴다.
    같은 문단이나 명시적으로 참조한 문단에 이미 마감 항목이 있으면
    (날짜가 달라도) 보완하지 않는다.
    """
    fields = output["fields"]
    existing = [
        item for item in fields["final_deadlines"]
        if item["item_status"] != "not_found"
    ]
    def resolve_paragraph(item):
            index = (
                source_trace.get(item["item_id"])
                if source_trace is not None
                else None
            )

            if index is None:
                index = _paragraph_of(item, paragraphs)

            return index

    covered = {
            index
            for item in existing
            if (index := resolve_paragraph(item)) is not None
        }

    coverage_uncertain = any(
            resolve_paragraph(item) is None for item in existing
        )
    added = []
    added_indices = []

    for action in fields["required_actions"]:
        if action["item_status"] != "present":
            continue

        normalized = action.get("normalized_value")
        due_date = normalized.get("due_date") if isinstance(normalized, dict) else None

        if (
            not isinstance(due_date, dict)
            or due_date.get("date_type") not in COMPLETABLE_DATE_TYPES
        ):
            continue

        paragraph_index = resolve_paragraph(action)

        if paragraph_index is None or coverage_uncertain:
            continue
        related = {paragraph_index, *referenced_paragraphs(paragraphs, paragraph_index)}
        if related & removed_deadline_sources:
            continue

        if paragraph_index in covered or covered.intersection(
            referenced_paragraphs(paragraphs, paragraph_index)
        ):
            continue
        quote = action.get("evidence_quote") or ""
        if not re.search(r"마감|기한|까지|이내|안에|deadline|\bdue\b|\bwithin\b", quote, re.IGNORECASE):
            continue
        if not any(
            _backs_completed_deadline(candidate, paragraphs, paragraph_index, quote, due_date)
            for candidate in date_candidates
        ):
            continue

        reasons = ["normalization_uncertain"]

        if due_date.get("date_type") == "time_unspecified":
            reasons.append("date_incomplete")

        added.append({
            "item_id": None,
            "item_status": "present",
            "source_value": action["evidence_quote"],
            "normalized_value": deepcopy(due_date),
            "evidence_quote": action["evidence_quote"],
            "source_location": deepcopy(action["source_location"]),
            "review_required": True,
            "review_reasons": reasons,
            "review_note": (
                "실행사항의 기한을 근거로 마감 항목을 자동으로 보완함. "
                "마감 대상이 맞는지 확인이 필요함."
            ),
        })
        added_indices.append(paragraph_index)
        covered.add(paragraph_index)
        logger.info(
            "실행사항 기한으로 마감 항목 보완 (paragraph_index=%s)",
            paragraph_index,
        )

    if not added:
        return

    for number, (item, index) in enumerate(
        zip(added, added_indices),
        start=len(existing) + 1,
    ):
        item["item_id"] = f"DL-{number:03d}"

        if source_trace is not None:
            source_trace[item["item_id"]] = index

    # 마감이 하나도 없어서 not_found만 있던 경우에는 not_found를 대체한다.
    fields["final_deadlines"] = existing + added


def _backs_completed_deadline(candidate, paragraphs, index, quote, due_date):
    if not isinstance(candidate, dict) or candidate.get("review_required"):
        return False
    location = candidate.get("source_location")
    source = candidate.get("source_text")
    if (not isinstance(location, dict) or not isinstance(source, str)
            or index not in _candidate_input_indices(candidate, location, paragraphs)
            or not contains_text(quote, source)):
        return False
    expected = candidate.get("normalized_value")
    if not isinstance(expected, dict):
        return False
    if expected.get("date_type") == "exact_date" and due_date.get("date_type") == "time_unspecified":
        expected = {**expected, "date_type": "time_unspecified"}
    return _same_date(expected, due_date)


def _quote_linked(first: Any, second: Any) -> bool:
    """두 인용문 중 하나가 다른 하나에 포함되면 True."""
    if not isinstance(first, str) or not isinstance(second, str):
        return False

    return (
        locate_text(first, second) is not None
        or locate_text(second, first) is not None
    )


def _paragraph_of(
    item: dict,
    paragraphs: list,
    source_trace: dict[str, int] | None = None,
):
    from ai.schedule_context import resolve_item_paragraph_index

    return resolve_item_paragraph_index(
        item,
        paragraphs,
        source_trace,
    )


def _linked_deadline_ids(
    action: dict,
    deadlines: list,
    paragraphs: list,
    source_trace: dict[str, int] | None = None,
) -> list[str]:
    """실행사항과 원문 근거로 연결되는 마감 항목 ID를 찾는다.

    - 같은 문단에 마감이 하나뿐이면:
      인용문이 겹치거나 날짜가 due_date와 같을 때
    - 같은 문단에 마감이 여러 개면:
      due_date가 있으면 날짜가 같은 마감만 연결한다.
      없으면 인용문이 겹치는 마감이 하나일 때만 연결한다.
    - 명시적으로 참조한 문단:
      날짜가 due_date와 같을 때 연결한다.
    """
    normalized = action["normalized_value"]
    due_date = normalized.get("due_date")

    action_paragraph = _paragraph_of(
        action, paragraphs, source_trace
    )

    if action_paragraph is None:
        return []

    references = referenced_paragraphs(
        paragraphs, action_paragraph
    )

    usable = [
        deadline for deadline in deadlines
        if deadline["item_status"] != "not_found"
        and deadline.get("source_value")
    ]

    same_paragraph = [
        d for d in usable
        if _paragraph_of(
            d, paragraphs, source_trace
        ) == action_paragraph
    ]

    if len(same_paragraph) <= 1:
        linked = [
            d for d in same_paragraph
            if _quote_linked(
                action["evidence_quote"], d["source_value"]
            )
            or _same_date(
                d.get("normalized_value"), due_date
            )
        ]

    elif due_date is not None:
        linked = [
            d for d in same_paragraph
            if _same_date(
                d.get("normalized_value"), due_date
            )
        ]

    else:
        overlapping = [
            d for d in same_paragraph
            if _quote_linked(
                action["evidence_quote"], d["source_value"]
            )
        ]

        linked = overlapping if len(overlapping) == 1 else []

    linked += [
        d for d in usable
        if _paragraph_of(
            d, paragraphs, source_trace
        ) in references
        and _same_date(
            d.get("normalized_value"), due_date
        )
    ]

    if (
        isinstance(due_date, dict)
        and due_date.get("date_type") == "conflict"
    ):
        action_key = item_obligation_key(
            paragraphs, action, source_trace
        )

        linked = [
            deadline
            for deadline in linked
            if action_key is not None
            and item_obligation_key(
                paragraphs, deadline, source_trace
            ) == action_key
        ]

    return list(dict.fromkeys(d["item_id"] for d in linked))

def _document_key(document: dict):
    """서류를 원문에서 찾을 때 쓰는 이름. 이름이 없으면 원문 값을 쓴다."""
    normalized = document.get("normalized_value")
    name = normalized.get("name") if isinstance(normalized, dict) else None

    if isinstance(name, str) and name.strip():
        return name.strip()

    source_value = document.get("source_value")
    return source_value.strip() if isinstance(source_value, str) and source_value.strip() else None


def _linked_document_ids(action: dict, documents: list, paragraphs: list,    source_trace: dict[str, int] | None = None,) -> list[str]:
    """실행사항과 원문 근거로 연결되는 서류 항목 ID를 찾는다.

    같은 문단에 있고 서류 이름이 실행사항의 인용문에 나와야 한다.
    그런 서류가 여러 개면 실행사항의 행동(action)에 이름이 들어 있는
    서류만 연결한다. ('신분증 제출' 행동에 같은 문장의 통장사본을
    연결하지 않는다.) 행동에 어느 서류 이름도 없으면 모두 연결한다.
    """
    action_text = action["normalized_value"].get("action") or ""
    quote = action.get("evidence_quote") or ""
    action_paragraph = _paragraph_of(action, paragraphs,source_trace)
    if action_paragraph is None:
        return []

    candidates = []

    for document in documents:
        if document["item_status"] == "not_found":
            continue

        key = _document_key(document)

        if (
            key
            and _paragraph_of(
                document, paragraphs, source_trace
            ) == action_paragraph
            and locate_text(quote, key) is not None
        ):
            candidates.append((document, key))

    if len(candidates) > 1:
        named = [(d, key) for d, key in candidates if key in action_text]
        if named:
            candidates = named

    return list(dict.fromkeys(d["item_id"] for d, _ in candidates))


def _deadline_obligation_keys(deadline, paragraphs, source_trace, date_candidates):
    index = _paragraph_of(deadline, paragraphs, source_trace)
    value = deadline.get("normalized_value")
    keys = set()
    if index is not None and isinstance(value, dict):
        for candidate in date_candidates:
            if not isinstance(candidate, dict):
                continue
            source = candidate.get("source_text")
            location = candidate.get("source_location")
            expected = candidate.get("normalized_value")
            if (isinstance(location, dict) and isinstance(source, str) and isinstance(expected, dict)
                    and index in _candidate_input_indices(candidate, location, paragraphs)
                    and contains_text(deadline.get("evidence_quote"), source)
                    and (_same_date(value, expected) or _same_date(value, range_end_value(expected)))):
                keys.add(obligation_key(paragraphs, index, source))
    if not keys:
        keys.add(item_obligation_key(paragraphs, deadline, source_trace))
    return keys


def _resolve_action_deadlines(output, paragraphs, source_trace=None, date_candidates=()):
    """Decide due dates and references using only the finalized deadline list."""
    fields = output["fields"]
    deadlines = fields["final_deadlines"]
    by_id = {item["item_id"]: item for item in deadlines}
    available = [item for item in deadlines if item["item_status"] in {"present", "insufficient_evidence"}]
    keys_by_id = {
        item["item_id"]: _deadline_obligation_keys(item, paragraphs, source_trace, date_candidates)
        for item in available
    }
    for action in fields["required_actions"]:
        original = action.get("normalized_value")
        if action["item_status"] != "present" or not isinstance(original, dict):
            continue
        document_ids = _linked_document_ids(action, fields["required_documents"], paragraphs, source_trace)
        key = item_obligation_key(paragraphs, action, source_trace)
        index = _paragraph_of(action, paragraphs, source_trace)
        references = referenced_paragraphs(paragraphs, index)
        same_obligation = [item for item in available if key is not None and key in keys_by_id[item["item_id"]]]
        if not same_obligation:
            referenced = [item for item in available if _paragraph_of(item, paragraphs, source_trace) in references]
            if len(referenced) == 1 and _linked_deadline_ids(action, referenced, paragraphs, source_trace):
                same_obligation = referenced

        # Plan conflict propagation without changing the output or its linked deadlines.
        planned = deepcopy(action)
        value = planned["normalized_value"]
        value["dependency_item_ids"] = [item["item_id"] for item in same_obligation]
        _propagate_conflicts_to_actions(
            {"fields": {"final_deadlines": deadlines, "required_actions": [planned]}},
            paragraphs, source_trace,
        )
        due_date = value.get("due_date")
        eligible = [
            by_id[item_id] for item_id in value["dependency_item_ids"]
            if by_id[item_id]["item_status"] == "present"
            and isinstance(by_id[item_id].get("normalized_value"), dict)
            and by_id[item_id]["normalized_value"].get("date_type") != "ambiguous"
        ]
        review_for_missing_due = {"evidence_insufficient", "normalization_uncertain"}.issubset(
            action.get("review_reasons", [])
        )
        matching = [
            item["item_id"] for item in eligible
            if _same_deadline(due_date, item["normalized_value"])
            or (due_date is None and not review_for_missing_due and len(eligible) == 1)
        ]
        value["dependency_item_ids"] = document_ids + matching

        if matching and isinstance(due_date, dict):
            if due_date.get("date_type") == "date_range":
                matched_values = [
                    by_id[item_id]["normalized_value"]
                    for item_id in matching
                ]
                if all(
                    item.get("date_type") in {
                        "exact_date", "exact_datetime", "time_unspecified"
                    }
                    for item in matched_values
                ):
                    due_date = range_end_value(due_date)
                    value["due_date"] = due_date

        if matching and due_date is not None:
            decision = "VERIFIED_DEADLINE_LINKED"
            if _same_date(original.get("due_date"), due_date):
                decision = "VERIFIED_DUE_DATE_RETAINED"
        elif due_date is not None:
            if due_date.get("date_type") == "ambiguous" or (same_obligation and not eligible):
                decision = "DATE_UNRESOLVED"
            elif eligible:
                decision = "DATE_MISMATCH"
            elif any(_same_deadline(due_date, item.get("normalized_value")) for item in available):
                decision = "DIFFERENT_OBLIGATION"
            else:
                decision = "NO_LINKABLE_DEADLINE"
            value["due_date"] = None
            _mark_unresolved_action_deadline(planned, same_obligation)
        elif matching:
            decision = "VERIFIED_DEADLINE_LINKED"
        elif (same_obligation and not eligible) or re.search(
            r"\d{1,2}\s*월\s*\d{1,2}\s*일\s*까지|\d+\s*(?:일|주|개월|영업일)\s*(?:이내|안에|전까지)",
            action.get("evidence_quote") or "",
        ):
            decision = "DATE_UNRESOLVED"
            _mark_unresolved_action_deadline(planned, same_obligation)
        else:
            decision = "NO_DUE_DATE"
        action.update(planned)
        item_id = action.get("item_id")
        if isinstance(item_id, str) and re.fullmatch(r"ACT-[0-9]{3,8}", item_id):
            logging.getLogger("uvicorn.error").info(
                "ai_action_deadline_decision %s",
                json.dumps({"stage": "final_action_deadline_resolution", "item_id": item_id,
                            "decision": decision, "deadline_ids": [
                                value for value in matching
                                if isinstance(value, str) and re.fullmatch(r"DL-[0-9]{3,8}", value)
                            ]}, separators=(",", ":")),
            )


def _mark_unresolved_action_deadline(action, linked):
    reasons = action["review_reasons"]
    for reason in ("evidence_insufficient", "normalization_uncertain"):
        if reason not in reasons:
            reasons.append(reason)
    if any("date_incomplete" in item.get("review_reasons", []) for item in linked) and "date_incomplete" not in reasons:
        reasons.append("date_incomplete")
    action["review_required"] = True
    note = "연결할 수 있는 확정 마감일이 없어 실행사항의 기한을 확인해야 합니다."
    existing = action.get("review_note") or ""
    if note not in existing:
        action["review_note"] = " ".join(filter(None, (existing, note)))


def _propagate_conflicts_to_actions(
    output: dict,
    paragraphs: list,
    source_trace: dict[str, int] | None = None,
) -> None:
    """원문에 근거한 충돌 마감일을 관련 실행사항에 전달한다."""
    deadlines = output["fields"]["final_deadlines"]
    by_id = {item["item_id"]: item for item in deadlines}

    for action in output["fields"]["required_actions"]:
        if action.get("item_status") != "present":
            continue

        normalized = action.get("normalized_value")
        if not isinstance(normalized, dict):
            continue

        dependencies = normalized.get("dependency_item_ids")
        if not isinstance(dependencies, list):
            continue

        action_paragraph = _paragraph_of(
            action, paragraphs, source_trace
        )

        direct_conflicts = []

        for item_id in dependencies:
            deadline = by_id.get(item_id)

            if not deadline or deadline.get("item_status") != "present":
                continue

            date = deadline.get("normalized_value")

            if isinstance(date, dict) and date.get("date_type") == "conflict":
                if (
                    _conflict_signature(date) is not None
                    and action_paragraph is not None
                    and _paragraph_of(
                        deadline, paragraphs, source_trace
                    ) == action_paragraph
                ):
                    direct_conflicts.append(deadline)

        if not direct_conflicts:
            continue

        signatures = {
            _conflict_signature(deadline["normalized_value"])
            for deadline in direct_conflicts
        }

        if len(signatures) != 1:
            continue

        signature = next(iter(signatures))

        action_key = item_obligation_key(
            paragraphs, action, source_trace
        )

        direct_keys = {
            item_obligation_key(
                paragraphs, deadline, source_trace
            )
            for deadline in direct_conflicts
        }

        if (
            None in direct_keys
            or len(direct_keys) != 1
            or action_key not in direct_keys
        ):
            continue

        obligation = next(iter(direct_keys))

        for deadline in deadlines:
            date = deadline.get("normalized_value")

            if (
                deadline.get("item_status") == "present"
                and isinstance(date, dict)
                and date.get("date_type") == "conflict"
                and _conflict_signature(date) == signature
                and item_obligation_key(
                    paragraphs, deadline, source_trace
                ) == obligation
                and deadline["item_id"] not in dependencies
            ):
                dependencies.append(deadline["item_id"])

        normalized["due_date"] = deepcopy(
            direct_conflicts[0]["normalized_value"]
        )

        reasons = action.setdefault("review_reasons", [])

        if "conflicting_source" not in reasons:
            reasons.append("conflicting_source")

        action["review_required"] = True

        existing_note = action.get("review_note")
        conflict_note = (
            "연결된 마감일 안내가 서로 충돌하므로 "
            "기한 확인이 필요합니다."
        )

        if conflict_note not in (existing_note or ""):
            action["review_note"] = " ".join(filter(None, (existing_note, conflict_note)))


# =========================================================
# 10. 중간 JSON → 최종 JSON
# =========================================================

def _resolve_conflicting_dates(
    intermediate: dict,
    document_input: dict,
    date_candidate_policy: DateCandidatePolicy = DateCandidatePolicy.STRICT,
) -> dict:
    """후보에 확인된 동일 신청 의무의 상충 마감만 conflict로 표시한다.

    중간 JSON이 이미 conflict_values를 갖는 경우도 검증한다.
    같은 모집 차수·같은 제출 의무의 판단 기준은 ai.schedule_context를
    따르며, validator도 같은 기준으로 최종 결과를 검증한다.
    """
    result = deepcopy(intermediate)
    fields = result.get("fields", {})
    candidates = document_input.get("date_candidates", [])
    if not isinstance(candidates, list):
        raise ExtractionInputError("date_candidates는 배열이어야 합니다.", reason="INVALID_DATE_CANDIDATES")
    paragraphs = document_input.get("paragraphs", [])
    if not isinstance(fields, dict) or not isinstance(paragraphs, list):
        return result

    def verified(item):
        """항목 문단의 날짜 후보 중 항목 날짜와 일치하는 (ISO 값, 후보 원문)을 반환한다."""
        index = item.get("paragraph_index")
        if type(index) is not int or not 0 <= index < len(paragraphs):
            return None
        paragraph = paragraphs[index].get("text", "")
        if not isinstance(paragraph, str):
            return None
        raw = item.get("normalized_value", {})
        if not isinstance(raw, dict):
            return None

        # 이 문단에 실제로 존재하는 단일 시점 날짜 후보 (ISO 값, 후보 원문)
        paragraph_isos = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            loc = candidate.get("source_location")
            cv = candidate.get("normalized_value")
            src = candidate.get("source_text")
            candidate_indices = (
                _candidate_input_indices(candidate, loc, paragraphs)
                if isinstance(loc, dict)
                else ()
            )
            if not isinstance(loc, dict) or index not in candidate_indices:
                continue
            if not isinstance(cv, dict) or not isinstance(src, str) or src not in paragraph:
                continue
            iso = cv.get("start_iso")
            if (
                date_candidate_policy == DateCandidatePolicy.REVIEW_FIRST
                and cv.get("date_type") == "open_ended"
                and iso is None
                and isinstance(cv.get("end_iso"), str)
            ):
                iso = cv["end_iso"]
            allowed_types = ["exact_datetime", "exact_date"]
            if date_candidate_policy == DateCandidatePolicy.REVIEW_FIRST:
                allowed_types.append("open_ended")
            if cv.get("date_type") not in tuple(allowed_types) or not isinstance(iso, str):
                continue
            if iso not in [found for found, _ in paragraph_isos]:
                paragraph_isos.append((iso, src))

        if raw.get("date_type") == "conflict":
            listed = raw.get("conflict_values") or [
                value for value in (raw.get("start_iso"), raw.get("end_iso")) if value
            ]
            if listed:
                matches = [
                    found
                    for found in paragraph_isos
                    if any(iso_equal(found[0], listed_value) for listed_value in listed)
                ]
                return matches[0] if matches else None
            # 모델이 충돌로 판단했지만 날짜 목록을 비워 둔 경우,
            # 이 문단의 날짜 후보가 하나뿐일 때만 그 값을 사용한다.
            # 같은 제출 의무에 서로 다른 날짜가 2개 이상 모여야 충돌로 확정된다.
            return paragraph_isos[0] if len(paragraph_isos) == 1 else None

        start = raw.get("start_iso")
        matches = [found for found in paragraph_isos if iso_equal(found[0], start)]
        return matches[0] if matches else None

    for field in ("periods", "final_deadlines"):
        items = fields.get(field, [])
        if not isinstance(items, list):
            continue

        # 날짜가 다르더라도 같은 모집 차수의 동일한 제출 의무일 때만 충돌로 묶는다.
        groups = {}
        for item in items:
            if not isinstance(item, dict) or item.get("item_status") != "present":
                continue
            val = item.get("normalized_value")
            if not isinstance(val, dict):
                continue
            if field != "final_deadlines":
                continue  # 서로 다른 기간은 충돌로 자동 묶지 않는다.
            found = verified(item)
            if not found:
                continue
            iso, date_text = found
            # 문단 전체가 아니라 이 날짜가 들어 있는 절로 제출 의무를 구분한다.
            key = obligation_key(paragraphs, item.get("paragraph_index"), date_text)
            if key:
                groups.setdefault(key, []).append((item, iso))

        for group in groups.values():
            dates_by_meaning = {}
            for _, iso in group:
                dates_by_meaning.setdefault(canonical_iso(iso), iso)
            dates = list(dates_by_meaning.values())
            if len(dates) < 2:
                continue
            for item, _ in group:
                val = item["normalized_value"]
                val.update(date_type="conflict", start_iso=None, end_iso=None,
                           conflict_values=dates)
                reasons = item.setdefault("review_reasons", [])
                if not isinstance(reasons, list):
                    raise OutputValidationError("review_reasons는 배열이어야 합니다.", reason="INVALID_STRUCTURE")
                if not any(x in reasons for x in ("conflict", "conflicting_source")):
                    reasons.append("conflicting_source")
                if not item.get("review_note"):
                    item["review_note"] = "같은 제출 의무에 서로 다른 마감일이 있어 확인이 필요합니다."

        # 명시적 conflict인데 후보 확인이 안 되면 임의로 값을 생성하지 않는다.
        for item in items:
            if not isinstance(item, dict) or item.get("item_status") != "present":
                continue
            val = item.get("normalized_value")
            if not isinstance(val, dict) or val.get("date_type") != "conflict":
                continue
            values = val.get("conflict_values", [])

            if (
                not isinstance(values, list)
                or len(values) < 2
                or any(not isinstance(v, str) for v in values)
                or len({canonical_iso(value) for value in values}) != len(values)
            ):
                raise OutputValidationError(
                    f"{field}: 충돌 날짜는 서로 다른 문자열 2개 이상이어야 합니다.",
                    reason="UNVERIFIED_DATE_CONFLICT",
                )

            # 각 날짜가 원문 후보로 확인되고, 이 항목과 같은 모집 차수의
            # 동일한 제출 의무에서 나온 것이어야 한다.
            missing, other_obligation = classify_conflict_dates(
                paragraphs,
                candidates,
                item.get("paragraph_index"),
                values,
                allow_open_ended=(
                    date_candidate_policy == DateCandidatePolicy.REVIEW_FIRST
                    and field == "final_deadlines"
                ),
            )

            if missing:
                raise OutputValidationError(
                    f"{field}: 충돌 날짜 중 원문 후보로 확인되지 않은 값이 있습니다. "
                    f"({missing})",
                    reason="UNVERIFIED_DATE_CONFLICT",
                )

            if other_obligation:
                raise OutputValidationError(
                    f"{field}: 같은 모집 차수의 동일한 제출 의무가 아닌 날짜를 "
                    f"충돌로 묶을 수 없습니다. ({other_obligation})",
                    reason="UNVERIFIED_DATE_CONFLICT",
                )

            val["start_iso"] = None
            val["end_iso"] = None
            reasons = item.setdefault("review_reasons", [])
            if "conflict" not in reasons and "conflicting_source" not in reasons:
                reasons.append("conflicting_source")
            if not item.get("review_note"):
                item["review_note"] = "상충하는 날짜가 있어 확인이 필요합니다."
    return result


GPA_ATTRIBUTE = re.compile(r"학\s*점|평\s*점|성\s*적|\bGPA\b", re.IGNORECASE)
GPA_THRESHOLD_OPERATORS = {
    "at_least": (r"(?:≥|>=|최소)", r"이\s*상"),
    "at_most": (r"(?:≤|<=|최대)", r"이\s*하"),
}


def _needs_image_condition_review(field, location, value, quote, paragraph):
    if field != "eligibility_conditions" or location.get("locator_type") != "image_region":
        return False
    from parser.ocr_regions import NOISY_TAIL, SCALE_QUALIFIER

    if NOISY_TAIL.search(quote) or _needs_image_gpa_review(field, location, value, quote):
        return True
    if not GPA_ATTRIBUTE.search(str(value.get("attribute") or "")):
        return False
    expected = SCALE_QUALIFIER.search(paragraph)
    if not expected:
        return bool(re.search(r"[({（][^\n)）}]*만\s*점", paragraph))
    qualifier_line = paragraph[paragraph.rfind("\n", 0, expected.start()) + 1:].split("\n", 1)[0]
    if re.search(r"[({（\[]", qualifier_line) and not re.search(r"[)）}\]]", qualifier_line):
        return True
    scale = re.escape(expected.group().split("만")[0].strip())
    rendered = " ".join(str(value.get(key) or "") for key in ("condition", "value", "unit"))
    return (SCALE_QUALIFIER.search(quote) is None
            or not re.search(rf"(?<![\d.]){scale}(?![\d.])\s*만\s*점|/\s*{scale}(?![\d.])", rendered))


def _needs_image_gpa_review(field: str, location: dict, value: dict, quote: str) -> bool:
    """An OCR number alone cannot establish a GPA threshold and its direction."""
    if field != "eligibility_conditions" or location.get("locator_type") != "image_region":
        return False
    attribute = value.get("attribute")
    number = value.get("value")
    comparator = value.get("comparator")
    if (not isinstance(attribute, str) or not GPA_ATTRIBUTE.search(attribute)
            or not isinstance(number, str) or not re.fullmatch(r"\d+(?:\.\d+)?", number.strip())
            or comparator not in GPA_THRESHOLD_OPERATORS):
        return False
    prefix, suffix = GPA_THRESHOLD_OPERATORS[comparator]
    quote = re.sub(r"(?<=\d)\s*([./])\s*(?=\d)", r"\1", quote)
    score = rf"(?<![\d./]){re.escape(number.strip())}(?![\d.])"
    scale = r"(?:/\d+(?:\.\d+)?)?"
    return not re.search(rf"{prefix}\s*{score}|{score}{scale}\s*(?:점\s*)?{suffix}", quote)


def _recover_navigation_action(
    paragraphs: list[dict], index: int, quote: str, action: str,
) -> EvidenceMatch | None:
    """Find the complete, explicit continuation of a verified navigation path."""
    paragraph = paragraphs[index]
    current = paragraph["text"]
    start = current.find(quote)
    suffix = current[start + len(quote):].strip() if start >= 0 else ""
    candidate_index = index
    if not suffix:
        candidate_index = index + 1
        if candidate_index == len(paragraphs):
            return None
        following = paragraphs[candidate_index]
        location, next_location = paragraph["source_location"], following["source_location"]
        if location.get("locator_type") != "pdf_text" or location.get("page") is None or any(
            location.get(key) != next_location.get(key)
            for key in ("locator_type", "page", "section", "table_index", "cell")
        ):
            return None
        suffix = following["text"].strip()

    continuation = re.fullmatch(r"에서\s*[,，]?\s*(.+?)[.。]?", suffix, re.DOTALL)
    if continuation is None:
        return None
    text = continuation.group(1).strip()
    if not (contains_text(text, action) and contains_text(action, text)):
        return None
    evidence = current[start:].strip() if candidate_index == index else suffix
    match = resolve_evidence_quote(paragraphs, candidate_index, evidence)
    return match if match.quote is not None and match.paragraph_index == candidate_index else None


def normalize_extraction(
    intermediate: dict,
    document_input: dict,
    *,
    date_candidate_policy: DateCandidatePolicy = DateCandidatePolicy.STRICT,
    source_trace: dict[str, int] | None = None,
    evidence_trace: dict[str, EvidenceDiagnostic] | None = None,
    removed_deadline_sources: frozenset[int] = frozenset(),
) -> dict:
    """중간 JSON을 최종 fields 형식으로 변환한다.

    원본 객체는 변경하지 않는다.
    결과는 별도의 스키마/grounding/lint 검증이 필요하다.
    """

    if not isinstance(date_candidate_policy, DateCandidatePolicy):
        raise ValueError("date_candidate_policy는 DateCandidatePolicy여야 합니다.")

    if not isinstance(document_input, dict):
        raise ExtractionInputError(
            "document_input은 객체여야 합니다.",
            reason="INVALID_DOCUMENT_INPUT",
        )

    if document_input.get("document_complete") is not True:
        raise ExtractionInputError(
            "전체 문서 입력이 아니므로 "
            "누락 항목을 확정할 수 없습니다.",
            reason="INCOMPLETE_DOCUMENT",
        )

    paragraphs = document_input.get("paragraphs")

    if not isinstance(paragraphs, list):
        raise ExtractionInputError(
            "document_input.paragraphs가 필요합니다.",
            reason="MISSING_PARAGRAPHS",
        )

    # 원문 문단은 모델 응답 검증보다 먼저 구조를 확인한다.
    for index, paragraph in enumerate(paragraphs):
        if (
            not isinstance(paragraph, dict)
            or not isinstance(paragraph.get("text"), str)
            or not isinstance(paragraph.get("source_location"), dict)
        ):
            raise ExtractionInputError(
                f"paragraphs[{index}]에 text 문자열과 "
                "source_location 객체가 필요합니다.",
                reason="INVALID_PARAGRAPH",
            )

        # 어댑터 입력은 모델 배열 인덱스와 원문 문단 번호를 분리한다.
        # 기존 입력은 source_location.paragraph_index 일치를 계속 검사한다.
        source_location = paragraph["source_location"]
        input_index = paragraph.get("input_index")
        if "input_index" in paragraph:
            if type(input_index) is not int or input_index != index:
                raise ExtractionInputError(
                    f"paragraphs[{index}].input_index가 실제 입력 순서와 "
                    "일치하지 않습니다.",
                    reason="INVALID_SOURCE_LOCATION",
                )
        elif "paragraph_index" in source_location:
            location_index = source_location["paragraph_index"]

            if type(location_index) is not int or location_index != index:
                raise ExtractionInputError(
                    f"paragraphs[{index}].source_location의 "
                    "paragraph_index가 실제 문단 번호와 일치하지 않습니다.",
                    reason="INVALID_SOURCE_LOCATION",
                )

    if not isinstance(intermediate, dict):
        raise OutputValidationError(
            "중간 결과는 JSON 객체여야 합니다.",
            reason="INVALID_STRUCTURE",
        )

    fields = intermediate.get("fields")

    if (
        not isinstance(fields, dict)
        or set(fields) != set(FIELDS)
    ):
        raise OutputValidationError(
            "중간 결과에 정확히 6개 필드가 필요합니다.",
            reason="MISSING_FIELDS",
        )

    if date_candidate_policy != DateCandidatePolicy.MODEL_ONLY:
        intermediate = _resolve_conflicting_dates(
            intermediate,
            document_input,
            date_candidate_policy,
        )
    fields = intermediate["fields"]

    output = {"fields": {}}

    for field, prefix in zip(FIELDS, PREFIXES):
        raw_items = fields[field]

        if not isinstance(raw_items, list):
            raise OutputValidationError(
                f"{field}: 배열이어야 합니다.",
                reason="INVALID_STRUCTURE",
            )

        # 빈 배열은 완전한 분석 범위에서만 not_found로 변환한다.
        # 부분 OCR 실패가 있으면 정보 부재를 주장할 수 없으므로 unverified를 쓴다.
        if not raw_items:
            if _coverage_is_partial(document_input):
                output["fields"][field] = [_unverified_item(
                    prefix,
                    "OCR 범위가 불완전하여 해당 정보의 존재 여부를 확인할 수 없습니다.",
                )]
                continue
            output["fields"][field] = [{
                "item_id": f"{prefix}-001",
                "item_status": "not_found",
                "source_value": None,
                "normalized_value": None,
                "evidence_quote": None,
                "source_location": _document_scope(),
                "review_required": False,
                "review_reasons": [],
                "review_note": None,
            }]
            continue

        items = []

        for number, raw in enumerate(raw_items, start=1):
            label = f"{field}[{number - 1}]"

            if not isinstance(raw, dict):
                raise OutputValidationError(
                    f"{label}: 객체여야 합니다.",
                    reason="INVALID_STRUCTURE",
                )

            status = raw.get("item_status")

            if status not in (
                "present",
                "insufficient_evidence",
            ):
                raise OutputValidationError(
                    f"{label}: 배열 내 상태는 "
                    "present 또는 insufficient_evidence만 "
                    "허용합니다. "
                    "정보가 없다면 빈 배열을 사용하세요.",
                    reason="INVALID_STATUS",
                )

            index = raw.get("paragraph_index")
            raw_quote = raw.get("evidence_quote")
            quote_length = len(raw_quote) if isinstance(raw_quote, str) else None

            if type(index) is not int or not 0 <= index < len(paragraphs):
                raise OutputValidationError(
                    f"{label}: 유효한 paragraph_index가 필요합니다.",
                    reason="INVALID_PARAGRAPH_INDEX",
                    diagnostic=EvidenceDiagnostic(
                        field=field, item_index=number - 1,
                        quote_length=quote_length,
                        restoration_reason="invalid_input_paragraph_index",
                    ),
                )

            match = resolve_evidence_quote(paragraphs, index, raw_quote)
            if match.quote is None:
                raise OutputValidationError(
                    f"{label}: 원문에서 evidence_quote를 고유하게 확인할 수 없습니다.",
                    reason="QUOTE_NOT_IN_SOURCE",
                    diagnostic=EvidenceDiagnostic(
                        field=field, item_index=number - 1, input_paragraph_index=index,
                        quote_length=quote_length, paragraph_length=len(paragraphs[index]["text"]),
                        normalization_applied=match.normalization_applied,
                        candidate_count=match.candidate_count,
                        restoration_reason="ambiguous_match" if match.candidate_count > 1 else "no_match",
                    ),
                )

            paragraph_index_corrected = match.paragraph_index != index
            index = match.paragraph_index
            paragraph = paragraphs[index]
            quote = match.quote
            if evidence_trace is not None:
                evidence_trace[f"{prefix}-{number:03d}"] = EvidenceDiagnostic(
                    field=field, item_index=number - 1, input_paragraph_index=index,
                    quote_length=quote_length, paragraph_length=len(paragraph["text"]),
                    normalization_applied=match.normalization_applied,
                    candidate_count=match.candidate_count,
                )

            # source_value는 반드시 실제 원문에 존재해야 한다.
            # null이면 인용문으로 대체하고, 원문에 없으면 인용문으로 복구하되
            # 모델의 오류를 숨기지 않도록 검토 대상으로 남긴다.
            source_value = raw.get("source_value") or quote
            source_value_repaired = False

            if isinstance(source_value, str):
                matched_source = locate_text(paragraph["text"], source_value)
                if matched_source is None:
                    # Restrict canonical value recovery to the already verified quote.
                    value_match = resolve_evidence_quote(
                        [{"text": quote}], 0, source_value,
                    )
                    if value_match.candidate_count > 1:
                        raise OutputValidationError(
                            f"{label}: source_value의 원문 위치가 모호합니다.",
                            reason="SOURCE_RESTORATION_FAILED",
                            diagnostic=EvidenceDiagnostic(
                                field=field, item_index=number - 1, input_paragraph_index=index,
                                quote_length=quote_length, paragraph_length=len(paragraph["text"]),
                                normalization_applied=value_match.normalization_applied,
                                candidate_count=value_match.candidate_count,
                                restoration_reason="ambiguous_value_location",
                            ),
                        )
                    matched_source = value_match.quote

                if matched_source is not None:
                    source_value = matched_source
                else:
                    source_value = quote
                    source_value_repaired = True
                    logger.info(
                        "%s: 원문에 없는 source_value를 인용문으로 복구 "
                        "(paragraph_index=%d)",
                        label,
                        index,
                    )

            # 인용문 복구 여부와 관계없이, 원문이 제출 의무를 부정하는데
            # required로 추출했다면 확정하지 않고 검토 대상으로 남긴다. (리뷰 #2)
            obligation_contradicted = False
            raw_value = raw.get("normalized_value")

            if (
                field == "required_documents"
                and status == "present"
                and isinstance(raw_value, dict)
                and raw_value.get("requiredness") == "required"
                and contradicts_required(paragraph["text"], raw_value.get("name"))
            ):
                raw = deepcopy(raw)
                raw["normalized_value"]["requiredness"] = "unknown"
                obligation_contradicted = True
                logger.info(
                    "%s: 원문이 제출 의무를 부정하여 requiredness를 unknown으로 변경",
                    label,
                )

            reasons = raw.get("review_reasons", [])

            if not isinstance(reasons, list):
                raise OutputValidationError(
                    f"{label}: review_reasons는 배열이어야 합니다.",
                    reason="INVALID_STRUCTURE",
                )

            reasons = deepcopy(reasons)

            # Gemini의 검토 사유 별칭을 공식 스키마 코드로 변환
            reason_aliases = {
                "conflict": "conflicting_source",
            }

            reasons = [
                reason_aliases.get(reason, reason)
                if isinstance(reason, str)
                else reason
                for reason in reasons
            ]

            warning_notes = []
            linked_warnings = _warnings_for_paragraph(document_input, index)
            warning_types = {warning.get("warning_type") for warning in linked_warnings}
            if "NUMERIC_CONFLICT" in warning_types:
                numeric_warnings = [
                    warning
                    for warning in linked_warnings
                    if warning.get("warning_type") == "NUMERIC_CONFLICT"
                ]
                conflict_is_verifiable = all(
                    warning.get("verified_source_count", 0) >= 2
                    for warning in numeric_warnings
                )
                if conflict_is_verifiable:
                    if "conflicting_source" not in reasons:
                        reasons.append("conflicting_source")
                elif status == "present":
                    # 두 상충 후보를 모두 원문 위치로 복원할 수 없으면 어느 값을
                    # 우선할지 추측하지 않는다. 관련 인용은 보존하되 값은 확정하지
                    # 않는 기존 insufficient_evidence 계약으로 낮춘다.
                    status = "insufficient_evidence"
                    raw = deepcopy(raw)
                    raw["normalized_value"] = None
                warning_notes.append(
                    "같은 원문 범위의 native/OCR 숫자 경고가 있어 값의 근거를 재확인해야 합니다."
                    if conflict_is_verifiable
                    else "숫자 충돌 경고의 양쪽 근거를 원문 위치로 확인할 수 없어 값을 확정하지 않았습니다."
                )
            if "PARTIAL_OCR_FAILURE" in warning_types:
                if "incomplete_coverage" not in reasons:
                    reasons.append("incomplete_coverage")
                warning_notes.append(
                    "같은 원문 범위의 OCR이 일부 실패하여 확인 가능한 근거만 유지했습니다."
                )

            if (
                status == "insufficient_evidence"
                and "evidence_insufficient" not in reasons
            ):
                reasons.append("evidence_insufficient")

            # 위치 보정이나 source_value 복구는 원문에 근거하지만,
            # 모델의 오류를 사용자에게 숨기지 않고 검토 대상으로 남긴다.
            if (
                (paragraph_index_corrected or source_value_repaired or obligation_contradicted)
                and "normalization_uncertain" not in reasons
            ):
                reasons.append("normalization_uncertain")

            review_required = bool(reasons)
            note = raw.get("review_note")

            correction_notes = []

            if paragraph_index_corrected:
                correction_notes.append(
                    "원문 인용 위치가 다른 문단에서 발견되어 문단 번호를 보정함."
                )

            if source_value_repaired:
                correction_notes.append(
                    "원문에 없는 source_value를 원문 인용으로 대체함."
                )

            if obligation_contradicted:
                correction_notes.append(
                    "원문이 제출 의무를 부정하는 표현을 포함하여 "
                    "필수 서류로 확정하지 않음. 제출 여부 확인이 필요함."
                )

            if correction_notes:
                extra = " ".join(correction_notes)
                note = (
                    f"{note.strip()} {extra}"
                    if isinstance(note, str) and note.strip()
                    else extra
                )

            if warning_notes:
                warning_note = " ".join(warning_notes)
                note = (
                    f"{note.strip()} {warning_note}"
                    if isinstance(note, str) and note.strip()
                    else warning_note
                )

            if review_required:
                if not isinstance(note, str) or not note.strip():
                    raise OutputValidationError(
                        f"{label}: 검토 사유가 있다면 "
                        "review_note를 작성해야 합니다.",
                        reason="MISSING_REVIEW_NOTE",
                    )

            elif note is not None:
                raise OutputValidationError(
                    f"{label}: 검토 사유가 없으면 "
                    "review_note는 null이어야 합니다.",
                    reason="UNEXPECTED_REVIEW_NOTE",
                )

            if status == "present":
                normalized = _normalize_value(
                    field,
                    raw.get("normalized_value"),
                    label,
                    quote,
                )

                # 기간 및 최종 마감일의 날짜 후보 매칭
                if field in ("periods", "final_deadlines"):
                    normalized = _align_date_with_candidates(
                        normalized,
                        quote,
                        index,
                        document_input,
                        label,
                        policy=date_candidate_policy,
                        allow_deadline_boundary=(field == "final_deadlines"),
                    )

                # 실행사항에 포함된 마감일도 동일하게 처리
                elif field == "required_actions":
                    action = normalized["action"]
                    if quote.count(">") >= 2 and not contains_text(quote, action):
                        recovered = None if normalized.get("condition") else _recover_navigation_action(
                            paragraphs, index, quote, action,
                        )
                        if recovered is not None and (
                            recovered.paragraph_index == index
                            or not _warnings_for_paragraph(document_input, recovered.paragraph_index)
                        ):
                            index, quote = recovered.paragraph_index, recovered.quote
                            paragraph = paragraphs[index]
                            source_value = locate_text(quote, action)
                            if evidence_trace is not None:
                                evidence_trace[f"{prefix}-{number:03d}"] = EvidenceDiagnostic(
                                    field=field, item_index=number - 1, input_paragraph_index=index,
                                    quote_length=len(quote), paragraph_length=len(paragraph["text"]),
                                    normalization_applied=recovered.normalization_applied,
                                    candidate_count=recovered.candidate_count,
                                )
                        else:
                            status, normalized, source_value = "insufficient_evidence", None, None
                            if "evidence_insufficient" not in reasons:
                                reasons.append("evidence_insufficient")
                            review_required = True
                            context_note = "신청 경로와 별도로 실제 수행 행동이 원문에 명시되어 있는지 확인해야 합니다."
                            note = f"{note} {context_note}" if note else context_note

                    if normalized is not None:
                        # Preserve the full quote; only narrow a display value that is
                        # the same action preceded by a clause attachment.
                        attached = re.fullmatch(r"(?:에서|으로|로)\s*[,，]\s*(.+)", source_value or "", re.DOTALL)
                        if attached and contains_text(attached[1], action) and contains_text(action, attached[1]):
                            source_value = locate_text(quote, action) or source_value
                    due_date = normalized.get("due_date") if normalized is not None else None

                    if due_date is not None:
                        normalized["due_date"] = (
                            _align_date_with_candidates(
                                due_date,
                                quote,
                                index,
                                document_input,
                                label + ".due_date",
                                referenced=referenced_paragraphs(paragraphs, index),
                                policy=date_candidate_policy,
                                allow_deadline_boundary=True,
                            )
                        )

            else:
                if raw.get("normalized_value") is not None:
                    raise OutputValidationError(
                        f"{label}: insufficient_evidence의 "
                        "normalized_value는 "
                        "null이어야 합니다.",
                        reason="UNEXPECTED_NORMALIZED_VALUE",
                    )

                normalized = None
            if normalized is not None and _needs_image_condition_review(
                field, paragraph["source_location"], normalized, quote, paragraph["text"],
            ):
                if "normalization_uncertain" not in reasons:
                    reasons.append("normalization_uncertain")
                review_required = True
                context_note = "OCR 인용과 신청 자격의 비교 또는 보충 조건을 원문에서 확인해야 합니다."
                note = f"{note.strip()} {context_note}" if isinstance(note, str) and note.strip() else context_note
            if source_trace is not None:
                source_trace[f"{prefix}-{number:03d}"] = index

            items.append({
                "item_id": f"{prefix}-{number:03d}",
                "item_status": status,
                "source_value": source_value,
                "normalized_value": normalized,
                "evidence_quote": quote,
                "source_location": deepcopy(
                    paragraph["source_location"]
                ),
                "review_required": review_required,
                "review_reasons": reasons,
                "review_note": note,
            })

        output["fields"][field] = items

    _complete_documents_from_actions(
        output,
        paragraphs,
        source_trace=source_trace,
    )
    _deduplicate_documents(output, source_trace)
    _complete_deadlines_from_actions(
        output,
        paragraphs,
        source_trace=source_trace,
        removed_deadline_sources=removed_deadline_sources,
        date_candidates=document_input.get("date_candidates", []),
    )
    _resolve_action_deadlines(output, paragraphs, source_trace, document_input.get("date_candidates", []))
    from ai.source_qualifiers import _FORM_SUBMIT

    for item in output["fields"]["required_actions"]:
        value = item.get("normalized_value")
        match = _FORM_SUBMIT.fullmatch(item.get("evidence_quote") or "")
        if match and isinstance(value, dict) and value.get("action") == f"{match['alias']} 제출":
            value["action"] = f"{match['alias']} 작성 후 제출"

    for field in ("periods", "final_deadlines"):
        for item in output["fields"][field]:
            index = (source_trace or {}).get(item["item_id"])
            if index is None:
                index = _paragraph_of(item, paragraphs)
            paragraph_text = (
                paragraphs[index]["text"]
                if type(index) is int and 0 <= index < len(paragraphs)
                else None
            )
            title = schedule_title(field, item, paragraph_text)
            if title is not None:
                item["title"] = title

    return output
