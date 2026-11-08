"""Gemini 추출 결과의 원문 근거, 날짜 후보, 필드 간 일관성을 검증한다.

날짜 후보가 제공된 경우에는 기존처럼 후보와 일치해야 한다.
후보가 아예 없는 경우에는 비교를 건너뛰며, 날짜 자체의 스키마 검증은
별도의 스키마 검증기가 담당한다.
"""

from __future__ import annotations

from typing import Any

from ai.extraction_errors import ExtractionInputError, OutputValidationError
from ai.text_utils import contains_text

MIN_QUOTE_LENGTH = 2
REQUIRE_SOURCE_VALUE_IN_TEXT = True
REFERENCEABLE_STATUSES = {"present", "insufficient_evidence"}
DATE_FIELDS = {"periods", "final_deadlines"}
PRESERVED_DATE_KEYS = (
    "start_iso", "end_iso", "timezone", "precision", "conflict_values",
    "relative_to_event", "offset_value", "offset_unit", "boundary",
)


def _item_id(item: dict, field: str, number: int) -> str:
    return item.get("item_id") or f"{field}[{number}]"


def _require_result(result: Any) -> dict:
    if not isinstance(result, dict) or not isinstance(result.get("fields"), dict):
        raise OutputValidationError(
            "추출 결과에 fields 객체가 필요합니다.", reason="INVALID_STRUCTURE"
        )
    for field, items in result["fields"].items():
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise OutputValidationError(
                f"{field}: 항목은 객체의 배열이어야 합니다.",
                reason="INVALID_STRUCTURE",
            )
    return result["fields"]


def _require_document(document_input: Any) -> list[dict]:
    if not isinstance(document_input, dict):
        raise ExtractionInputError(
            "document_input은 객체여야 합니다.", reason="INVALID_DOCUMENT_INPUT"
        )
    if document_input.get("document_complete") is not True:
        raise ExtractionInputError(
            "전체 문서 입력이 아닙니다.", reason="INCOMPLETE_DOCUMENT"
        )
    paragraphs = document_input.get("paragraphs")
    if not isinstance(paragraphs, list):
        raise ExtractionInputError(
            "document_input.paragraphs가 필요합니다.", reason="MISSING_PARAGRAPHS"
        )
    for index, paragraph in enumerate(paragraphs):
        if (
            not isinstance(paragraph, dict)
            or not isinstance(paragraph.get("text"), str)
            or not isinstance(paragraph.get("source_location"), dict)
        ):
            raise ExtractionInputError(
                f"paragraphs[{index}]에 text 문자열과 source_location 객체가 필요합니다.",
                reason="INVALID_PARAGRAPH",
            )
    return paragraphs


def _require_candidates(document_input: dict) -> list[dict]:
    candidates = document_input.get("date_candidates", [])
    if candidates is None:
        candidates = []
    if not isinstance(candidates, list) or any(
        not isinstance(candidate, dict) for candidate in candidates
    ):
        raise ExtractionInputError(
            "date_candidates는 객체의 배열이어야 합니다.",
            reason="INVALID_DATE_CANDIDATES",
        )
    return candidates


def _source_evidence_errors(result: dict, document_input: dict) -> list[str]:
    fields = _require_result(result)
    paragraphs = _require_document(document_input)
    errors: list[str] = []

    for field, items in fields.items():
        for number, item in enumerate(items):
            item_id = _item_id(item, field, number)
            if item.get("item_status") == "not_found":
                continue

            quote = item.get("evidence_quote")
            if not isinstance(quote, str) or len("".join(quote.split())) < MIN_QUOTE_LENGTH:
                errors.append(f"{item_id}: 원문 인용이 없거나 너무 짧습니다.")
                continue

            location = item.get("source_location")
            if not isinstance(location, dict):
                errors.append(f"{item_id}: 원문 위치가 없습니다.")
                continue

            index = location.get("paragraph_index")
            if type(index) is not int:
                errors.append(f"{item_id}: 문단 인덱스가 없습니다.")
                continue
            if not 0 <= index < len(paragraphs):
                errors.append(f"{item_id}: 문단 인덱스가 범위를 벗어났습니다.")
                continue

            paragraph = paragraphs[index]
            paragraph_text = paragraph["text"]
            if not contains_text(paragraph_text, quote):
                errors.append(f"{item_id}: 원문에 없는 인용입니다.")
                continue

            source_value = item.get("source_value")
            if (
                REQUIRE_SOURCE_VALUE_IN_TEXT
                and isinstance(source_value, str)
                and source_value.strip()
                and not contains_text(paragraph_text, source_value)
            ):
                errors.append(f"{item_id}: source_value가 원문에 없습니다.")

            if location != paragraph["source_location"]:
                errors.append(f"{item_id}: 원문 위치가 일치하지 않습니다.")
    return errors


def _normalized_of(candidate: dict) -> dict:
    value = candidate.get("normalized_value")
    return value if isinstance(value, dict) else {}


def _date_candidate_errors(result: dict, document_input: dict) -> list[str]:
    fields = _require_result(result)
    _require_document(document_input)
    candidates = _require_candidates(document_input)
    errors: list[str] = []

    # 후보가 제공되지 않았다면 비교할 기준이 없다. 날짜의 형식 자체는 스키마에서 검사한다.
    if not candidates:
        return errors

    candidate_values = [_normalized_of(candidate) for candidate in candidates]

    for field, items in fields.items():
        if field not in DATE_FIELDS and field != "required_actions":
            continue
        for number, item in enumerate(items):
            item_id = _item_id(item, field, number)
            value = item.get("normalized_value")
            if field == "required_actions":
                value = value.get("due_date") if isinstance(value, dict) else None
            if not isinstance(value, dict):
                continue

            if value.get("date_type") == "conflict":
                available_dates = {
                    date_value
                    for candidate in candidate_values
                    for key in ("start_iso", "end_iso")
                    if isinstance((date_value := candidate.get(key)), str)
                }
                conflict_values = value.get("conflict_values") or []
                if (
                    not isinstance(conflict_values, list)
                    or any(not isinstance(v, str) for v in conflict_values)
                    or not set(conflict_values).issubset(available_dates)
                ):
                    errors.append(f"{item_id}: 충돌 날짜 후보가 일치하지 않습니다.")
                continue

            matched = any(
                all(value.get(key) == candidate.get(key) for key in PRESERVED_DATE_KEYS)
                and (
                    value.get("date_type") == candidate.get("date_type")
                    or (
                        candidate.get("date_type") == "exact_date"
                        and value.get("date_type") == "time_unspecified"
                    )
                )
                for candidate in candidate_values
            )
            if not matched:
                errors.append(f"{item_id}: 날짜 후보와 추출 결과가 일치하지 않습니다.")
    return errors


def _raise_if_errors(title: str, errors: list[str], reason: str) -> None:
    if errors:
        raise OutputValidationError(
            title + "\n" + "\n".join(f"- {error}" for error in errors),
            reason=reason,
        )


def validate_source_evidence(result: dict, document_input: dict) -> None:
    """Gemini 추출 결과의 원문 인용과 위치를 검증한다."""
    _raise_if_errors(
        "원문 근거 검증 실패:",
        _source_evidence_errors(result, document_input),
        "SOURCE_EVIDENCE_MISMATCH",
    )


def validate_date_candidates(result: dict, document_input: dict) -> None:
    """제공된 날짜 후보와 추출 날짜의 일치 여부를 검증한다."""
    _raise_if_errors(
        "날짜 후보 검증 실패:",
        _date_candidate_errors(result, document_input),
        "DATE_CANDIDATE_MISMATCH",
    )


def validate_grounding(result: dict, document_input: dict) -> None:
    """원문 근거와 날짜 후보 오류를 모아 보고한다."""
    _raise_if_errors(
        "근거 검증 실패:",
        _source_evidence_errors(result, document_input)
        + _date_candidate_errors(result, document_input),
        "GROUNDING_FAILED",
    )


def validate_cross_field_consistency(result: dict) -> None:
    """중복 ID, 참조 가능 ID, 실행사항 due_date의 구조적 일관성을 검증한다.

    present와 insufficient_evidence는 참조할 수 있고 not_found는 참조할 수 없다.
    """
    fields = _require_result(result)
    deadlines = fields.get("final_deadlines", [])
    documents = fields.get("required_documents", [])
    actions = fields.get("required_actions", [])
    errors: list[str] = []

    all_ids: set[str] = set()
    for field_name, items in fields.items():
        for number, item in enumerate(items):
            item_id = _item_id(item, field_name, number)
            if not isinstance(item_id, str):
                errors.append(f"{field_name}[{number}]: item_id는 문자열이어야 합니다.")
                continue
            if item_id in all_ids:
                errors.append(f"중복된 item_id 발견: {item_id}")
            all_ids.add(item_id)

    deadline_ids = {
        item.get("item_id")
        for item in deadlines
        if item.get("item_status") in REFERENCEABLE_STATUSES
        and isinstance(item.get("item_id"), str)
    }
    document_ids = {
        item.get("item_id")
        for item in documents
        if item.get("item_status") in REFERENCEABLE_STATUSES
        and isinstance(item.get("item_id"), str)
    }
    allowed_ids = deadline_ids | document_ids

    for action in actions:
        if action.get("item_status") != "present":
            continue
        normalized = action.get("normalized_value")
        if not isinstance(normalized, dict):
            continue
        action_id = action.get("item_id")
        dependencies = normalized.get("dependency_item_ids")
        if dependencies is None:
            dependencies = []
        if not isinstance(dependencies, list):
            errors.append(f"{action_id}: dependency_item_ids는 배열이어야 합니다.")
            continue
        for dependency_id in dependencies:
            if not isinstance(dependency_id, str) or dependency_id not in allowed_ids:
                errors.append(
                    f"{action_id}: 존재하지 않거나 참조할 수 없는 ID {dependency_id!r}"
                )
        if normalized.get("due_date") is not None and not deadline_ids:
            errors.append(
                f"{action_id}: due_date가 존재하지만 "
                "참조 가능한 final_deadlines 항목이 없습니다."
            )

    _raise_if_errors(
        "필드 간 일관성 검증 실패:", errors, "CROSS_FIELD_INCONSISTENT"
    )


def find_possible_omissions(result: dict) -> list[str]:
    """서류 항목은 있지만 같은 문단에 실행사항이 없으면 경고 후보로 반환한다."""
    fields = _require_result(result)
    action_paragraphs = {
        (action.get("source_location") or {}).get("paragraph_index")
        for action in fields.get("required_actions", [])
        if action.get("item_status") == "present"
        and isinstance(action.get("source_location"), dict)
    }
    return [
        document.get("item_id")
        for document in fields.get("required_documents", [])
        if document.get("item_status") in REFERENCEABLE_STATUSES
        and isinstance(document.get("source_location"), dict)
        and document["source_location"].get("paragraph_index") not in action_paragraphs
    ]
