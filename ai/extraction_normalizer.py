"""Gemini 중간 추출 JSON을 최종 answer_key 스키마로 변환한다.

- 원문 근거가 없는 의미 정보는 추측하지 않는다.
- 명확하게 식별 가능한 표현만 스키마 허용값으로 변환한다.
- 비어 있는 필드 []는 not_found 항목으로 변환한다.
- 날짜 후보와 일치하는 경우 후보의 시간대 정보를 활용한다.
- 마감일과 실행사항의 연결은 최종 ID가 정해진 뒤 Python이 보완한다.
- 최종 결과는 별도의 스키마/grounding/lint 검증을 거쳐야 한다.
"""

from __future__ import annotations

import logging
import re
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit

from ai.extraction_errors import ExtractionInputError, OutputValidationError
from ai.schedule_context import classify_conflict_dates, obligation_key
from ai.text_utils import locate_text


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

    if date_type in ("exact_date", "exact_datetime"):
        if start_iso is None and end_iso is None:
            raise OutputValidationError(
                f"{label}: {date_type}인데 ISO 날짜가 없습니다. "
                "연도 등 필수 정보가 부족하면 "
                "insufficient_evidence와 "
                "normalized_value=null을 사용해야 합니다.",
                reason="EXACT_DATE_WITHOUT_ISO",
            )

    for key, default in DATE_DEFAULTS.items():
        value.setdefault(key, deepcopy(default))

    return value


# =========================================================
# 4. 날짜 후보와 일치시키기
# =========================================================

def _align_date_with_candidates(
    value: dict,
    evidence_quote: str,
    paragraph_index: int,
    document_input: dict,
    label: str,
) -> dict:
    """날짜와 원문 위치가 일치하는 후보의 시간대를 사용한다.

    후보와 날짜의 핵심 값이 모두 일치할 때만 보완한다.
    일치하지 않는 날짜를 임의로 변경하지 않는다.
    """
    value = deepcopy(value)

    candidates = document_input.get("date_candidates", [])

    if not isinstance(candidates, list):
        raise ExtractionInputError(
            f"{label}: date_candidates는 배열이어야 합니다.",
            reason="INVALID_DATE_CANDIDATES",
        )

    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue

        location = candidate.get("source_location", {})

        if not isinstance(location, dict):
            continue

        if location.get("paragraph_index") != paragraph_index:
            continue

        source_text = candidate.get("source_text", "")

        if not isinstance(source_text, str) or not source_text:
            continue

        if (
            source_text not in evidence_quote
            and evidence_quote not in source_text
        ):
            continue

        expected = candidate.get("normalized_value", {})

        if not isinstance(expected, dict):
            continue

        keys = (
            "start_iso",
            "end_iso",
            "precision",
        )

        if not all(
            value.get(key) == expected.get(key)
            for key in keys
        ):
            continue

        # 날짜 유형은 같아야 한다. 단, 날짜만 있는 후보(exact_date)를
        # 마감 문맥에서 time_unspecified로 표현하는 것은 허용한다.
        # (validator의 _date_value_matches와 같은 규칙)
        if not (
            value.get("date_type") == expected.get("date_type")
            or (
                expected.get("date_type") == "exact_date"
                and value.get("date_type") == "time_unspecified"
            )
        ):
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

    for key, default in DEFAULTS[field].items():
        value.setdefault(key, deepcopy(default))

    # 자격 조건 비교 연산자 정규화
    if field == "eligibility_conditions":
        comparator = value.get("comparator")

        if comparator in COMPARATOR_ALIASES:
            value["comparator"] = COMPARATOR_ALIASES[comparator]

    # 신청 방법의 불필요한 null 속성 제거
    elif field == "application_methods":
        if value.get("description") is None:
            value.pop("description", None)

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


# =========================================================
# 9. 마감일과 실행사항 연결
# =========================================================

def _link_deadline_dependencies(output: dict) -> None:
    """같은 문단의 마감일을 실행사항의 dependency_item_ids에 연결한다.

    최종 item_id가 정해진 뒤에 Python이 연결하므로 모델이 ID를
    미리 예측할 필요가 없다. 모델이 넣은 연결은 사용하지 않고
    원문 위치와 인용 근거로 다시 계산한다.
    """
    deadlines = output["fields"]["final_deadlines"]

    for action in output["fields"]["required_actions"]:
        if action["item_status"] != "present":
            continue

        normalized = action.get("normalized_value")

        if not isinstance(normalized, dict):
            continue

        dependencies = []
        normalized["dependency_item_ids"] = dependencies

        for deadline in deadlines:
            if (
                deadline["item_status"] == "not_found"
                or not deadline.get("source_value")
            ):
                continue

            same_paragraph = (
                deadline["source_location"].get("paragraph_index")
                == action["source_location"].get("paragraph_index")
            )

            if (
                same_paragraph
                and locate_text(
                    action["evidence_quote"],
                    deadline["source_value"],
                )
                is not None
                and deadline["item_id"] not in dependencies
            ):
                dependencies.append(deadline["item_id"])


def _propagate_conflicts_to_actions(output: dict) -> None:
    """원문에 근거한 충돌 마감일을 관련 실행사항에 전달한다.

    직접 연결된 DL이 충돌인 경우에만 적용한다. 충돌 집합이 동일한
    다른 DL도 함께 연결하고, 행동 자체는 유지하되 due_date는
    충돌 객체로 설정한다. 원문과 무관한 마감일은 연결하지 않는다.
    """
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

        direct_conflicts = []
        for item_id in dependencies:
            deadline = by_id.get(item_id)
            if not deadline or deadline.get("item_status") != "present":
                continue
            date = deadline.get("normalized_value")
            if isinstance(date, dict) and date.get("date_type") == "conflict":
                values = date.get("conflict_values")
                if (isinstance(values, list) and len(set(values)) >= 2
                        and deadline.get("source_location", {}).get("paragraph_index")
                        == action.get("source_location", {}).get("paragraph_index")):
                    direct_conflicts.append(deadline)

        if not direct_conflicts:
            continue

        # 여러 별도 충돌이 한 행동에 연결된 경우 임의로 하나를 고르지 않는다.
        signatures = {tuple(sorted(set(d["normalized_value"]["conflict_values"])))
                      for d in direct_conflicts}
        if len(signatures) != 1:
            continue
        signature = next(iter(signatures))
        for deadline in deadlines:
            date = deadline.get("normalized_value")
            if (deadline.get("item_status") == "present"
                    and isinstance(date, dict)
                    and date.get("date_type") == "conflict"
                    and tuple(sorted(set(date.get("conflict_values", [])))) == signature
                    and deadline["item_id"] not in dependencies):
                dependencies.append(deadline["item_id"])

        normalized["due_date"] = deepcopy(direct_conflicts[0]["normalized_value"])
        reasons = action.setdefault("review_reasons", [])
        if "conflicting_source" not in reasons:
            reasons.append("conflicting_source")
        action["review_required"] = True
        existing_note = action.get("review_note")
        conflict_note = "연결된 마감일 안내가 서로 충돌하므로 기한 확인이 필요합니다."
        action["review_note"] = (
            f"{existing_note} {conflict_note}" if existing_note else conflict_note
        )


# =========================================================
# 10. 중간 JSON → 최종 JSON
# =========================================================

def _resolve_conflicting_dates(intermediate: dict, document_input: dict) -> dict:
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
        """항목 문단의 날짜 후보 중 항목 날짜와 일치하는 ISO 값을 반환한다."""
        index = item.get("paragraph_index")
        if type(index) is not int or not 0 <= index < len(paragraphs):
            return None
        paragraph = paragraphs[index].get("text", "")
        if not isinstance(paragraph, str):
            return None
        raw = item.get("normalized_value", {})
        if not isinstance(raw, dict):
            return None

        # 이 문단에 실제로 존재하는 단일 시점 날짜 후보
        paragraph_isos = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            loc = candidate.get("source_location")
            cv = candidate.get("normalized_value")
            src = candidate.get("source_text")
            if not isinstance(loc, dict) or loc.get("paragraph_index") != index:
                continue
            if not isinstance(cv, dict) or not isinstance(src, str) or src not in paragraph:
                continue
            iso = cv.get("start_iso")
            if cv.get("date_type") not in ("exact_datetime", "exact_date") or not isinstance(iso, str):
                continue
            paragraph_isos.append(iso)
        paragraph_isos = list(dict.fromkeys(paragraph_isos))

        if raw.get("date_type") == "conflict":
            listed = raw.get("conflict_values") or [
                value for value in (raw.get("start_iso"), raw.get("end_iso")) if value
            ]
            if listed:
                matches = [iso for iso in paragraph_isos if iso in listed]
                return matches[0] if matches else None
            # 모델이 충돌로 판단했지만 날짜 목록을 비워 둔 경우,
            # 이 문단의 날짜 후보가 하나뿐일 때만 그 값을 사용한다.
            # 같은 제출 의무에 서로 다른 날짜가 2개 이상 모여야 충돌로 확정된다.
            return paragraph_isos[0] if len(paragraph_isos) == 1 else None

        start = raw.get("start_iso")
        return start if start in paragraph_isos else None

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
            key = obligation_key(paragraphs, item.get("paragraph_index"))
            iso = verified(item)
            if key and iso:
                groups.setdefault(key, []).append((item, iso))

        for group in groups.values():
            dates = list(dict.fromkeys(iso for _, iso in group))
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
                or len(set(values)) != len(values)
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


def normalize_extraction(
    intermediate: dict,
    document_input: dict,
) -> dict:
    """중간 JSON을 최종 fields 형식으로 변환한다.

    원본 객체는 변경하지 않는다.
    결과는 별도의 스키마/grounding/lint 검증이 필요하다.
    """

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

        # 모든 문단의 위치 정보가 실제 문단 번호와 일치하는지 확인한다.
        source_location = paragraph["source_location"]

        if "paragraph_index" in source_location:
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

    intermediate = _resolve_conflicting_dates(intermediate, document_input)
    fields = intermediate["fields"]

    output = {"fields": {}}

    for field, prefix in zip(FIELDS, PREFIXES):
        raw_items = fields[field]

        if not isinstance(raw_items, list):
            raise OutputValidationError(
                f"{field}: 배열이어야 합니다.",
                reason="INVALID_STRUCTURE",
            )

        # 빈 배열은 not_found로 변환한다.
        if not raw_items:
            output["fields"][field] = [{
                "item_id": f"{prefix}-001",
                "item_status": "not_found",
                "source_value": None,
                "normalized_value": None,
                "evidence_quote": None,
                "source_location": _document_scope(),
                "review_required": True,
                "review_reasons": ["missing_context"],
                "review_note": (
                    "문서에서 해당 정보가 확인되지 않아 "
                    "검토가 필요합니다."
                ),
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

            if (
                type(index) is not int
                or not 0 <= index < len(paragraphs)
            ):
                raise OutputValidationError(
                    f"{label}: 유효한 "
                    "paragraph_index가 필요합니다.",
                    reason="INVALID_PARAGRAPH_INDEX",
                )

            paragraph = paragraphs[index]
            raw_quote = raw.get("evidence_quote")

            # 공백 차이는 허용하되, 결과에는 원문 그대로의 문자열을 쓴다.
            quote = (
                locate_text(paragraph["text"], raw_quote)
                if isinstance(raw_quote, str)
                else None
            )

            matches = []
            paragraph_index_corrected = False

            if quote is None and isinstance(raw_quote, str):
                matches = [
                    p_index
                    for p_index, other in enumerate(paragraphs)
                    if locate_text(other["text"], raw_quote) is not None
                ]

                # 인용이 다른 문단 한 곳에만 그대로 나타나면
                # (문단 번호를 틀린 경우) 그 문단으로 바로잡는다.
                # 인용문은 원문과 일치해야 하므로 정보가 늘어나지 않는다.
                if len(matches) == 1:
                    index = matches[0]
                    paragraph_index_corrected = True
                    paragraph = paragraphs[index]
                    quote = locate_text(paragraph["text"], raw_quote)

                    logger.info(
                        "%s: paragraph_index를 %d(으)로 보정",
                        label,
                        index,
                    )

            if quote is None and field == "required_documents":
                candidate_name = (raw.get("normalized_value") or {}).get("name") if isinstance(raw.get("normalized_value"), dict) else None
                original = paragraph["text"]
                if (isinstance(candidate_name, str) and candidate_name.strip()
                    and candidate_name in original
                    and isinstance(raw.get("source_value"), str)
                    and raw["source_value"] in original):
                    # 원문 문장 자체로 교체하며, 모델의 잘못된 인용은 검토 대상으로 남긴다.
                    quote = original
                    raw = deepcopy(raw)

                    # 복구된 인용문만으로 서류 필수 여부를 확정할 수 없으므로
                    # unknown으로 변경하고 사용자 검토를 요청한다.
                    normalized = raw.get("normalized_value")
                    if isinstance(normalized, dict):
                        normalized["requiredness"] = "unknown"

                    reasons_fix = raw.setdefault("review_reasons", [])
                    if "normalization_uncertain" not in reasons_fix:
                        reasons_fix.append("normalization_uncertain")

                    raw["review_note"] = (
                        (raw.get("review_note") or "")
                        + " 원문과 불일치한 서류 인용을 원문 문장으로 보정했으며, "
                        "서류 필수 여부는 재확인이 필요함."
                    ).strip()

            if quote is None:
                # 문단 번호와 후보 번호만 안내한다 (원문 내용은 포함하지 않음).
                raise OutputValidationError(
                    f"{label}: evidence_quote가 "
                    "원문에 정확히 존재해야 합니다. "
                    f"(paragraph_index={index}, "
                    f"인용이 발견되는 문단: {matches or '없음'})",
                    reason="QUOTE_NOT_IN_SOURCE",
                )

            # source_value는 반드시 실제 원문에 존재해야 한다.
            # null이면 인용문으로 대체하고, 원문에 없으면 인용문으로 복구하되
            # 모델의 오류를 숨기지 않도록 검토 대상으로 남긴다.
            source_value = raw.get("source_value") or quote
            source_value_repaired = False

            if isinstance(source_value, str):
                matched_source = locate_text(paragraph["text"], source_value)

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

            if (
                status == "insufficient_evidence"
                and "evidence_insufficient" not in reasons
            ):
                reasons.append("evidence_insufficient")

            # 위치 보정이나 source_value 복구는 원문에 근거하지만,
            # 모델의 오류를 사용자에게 숨기지 않고 검토 대상으로 남긴다.
            if (
                (paragraph_index_corrected or source_value_repaired)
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

            if correction_notes:
                extra = " ".join(correction_notes)
                note = (
                    f"{note.strip()} {extra}"
                    if isinstance(note, str) and note.strip()
                    else extra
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
                    )

                # 실행사항에 포함된 마감일도 동일하게 처리
                elif field == "required_actions":
                    due_date = normalized.get("due_date")

                    if due_date is not None:
                        normalized["due_date"] = (
                            _align_date_with_candidates(
                                due_date,
                                quote,
                                index,
                                document_input,
                                label + ".due_date",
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

    _link_deadline_dependencies(output)
    _propagate_conflicts_to_actions(output)

    return output