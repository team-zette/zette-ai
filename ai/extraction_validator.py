"""Gemini 추출 결과의 원문 근거, 날짜 후보, 필드 간 일관성을 검증한다.

날짜는 원문에 실제로 존재하는 날짜 후보와 값·위치가 모두 일치해야 한다.
후보가 하나도 없으면 날짜를 확정할 근거가 없으므로 검증에 실패한다.
충돌 날짜는 각 날짜가 같은 모집 차수의 동일한 제출 의무에서 확인되어야 한다.
원문에서 대체 관계로 연결된 서류를 대체 그룹 없이 모두 필수로 추출하면 거부한다.
원문이 제출 의무를 부정하는 서류를 필수로 추출하면 거부한다.
"""

from __future__ import annotations

import re
from typing import Any

from ai.document_obligation import contradicts_required
from ai.extraction_errors import CrossFieldDiagnostic, ExtractionInputError, OutputValidationError
from ai.schedule_context import (
    classify_conflict_dates,
    input_paragraph_index,
    item_obligation_key,
    referenced_paragraphs,
)
from ai.text_utils import contains_text
from ai.date_value_utils import canonical_iso, iso_equal, range_end_value
from ai.schedule_title import schedule_title
from extraction.merge_policy import DateCandidatePolicy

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


def _input_paragraph_index(
    location: dict | None,
    quote: str | None,
    paragraphs: list[dict],
) -> int | None:
    """원문 위치와 모델 입력 배열 인덱스를 어댑터 경계에서 분리한다."""
    return input_paragraph_index(paragraphs, location, quote)


def _conflict_dependency_errors(
    result: dict,
    paragraphs: list[dict],
    source_trace: dict[str, int] | None = None,
) -> list[str]:
    """동일한 충돌 날짜 집합만으로 다른 제출 의무가 연결되지 않았는지 확인한다."""
    fields = _require_result(result)
    deadlines = {
        item.get("item_id"): item
        for item in fields.get("final_deadlines", [])
        if isinstance(item.get("item_id"), str)
    }
    errors = []

    def signature(value):
        if not isinstance(value, dict) or value.get("date_type") != "conflict":
            return None
        values = value.get("conflict_values")
        if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
            return None
        normalized = tuple(sorted({canonical_iso(v) for v in values}))
        return normalized if len(normalized) >= 2 else None

    for action in fields.get("required_actions", []):
        if action.get("item_status") != "present":
            continue
        normalized = action.get("normalized_value")
        if not isinstance(normalized, dict):
            continue
        action_signature = signature(normalized.get("due_date"))
        if action_signature is None:
            continue
        action_key = item_obligation_key(paragraphs, action, source_trace)
        for dependency_id in normalized.get("dependency_item_ids") or []:
            deadline = deadlines.get(dependency_id)
            if deadline is None or signature(deadline.get("normalized_value")) != action_signature:
                continue
            deadline_key = item_obligation_key(paragraphs, deadline,source_trace)
            if action_key is None or deadline_key is None or deadline_key != action_key:
                errors.append(
                    f"{action.get('item_id')}: 충돌 마감 {dependency_id}가 "
                    "동일한 제출 의무의 원문 근거로 확인되지 않습니다."
                )

    return errors


def _source_evidence_errors(
    result: dict,
    document_input: dict,
    source_trace: dict[str, int] | None = None,
) -> list[str]:
    from ai.schedule_context import resolve_item_paragraph_index
    fields = _require_result(result)
    paragraphs = _require_document(document_input)
    errors: list[str] = []

    for field, items in fields.items():
        for number, item in enumerate(items):
            item_id = _item_id(item, field, number)
            if item.get("item_status") in {
                "not_found", "not_applicable", "unverified",
            }:
                if field in DATE_FIELDS and "title" in item:
                    errors.append(f"{item_id}: 근거 없는 일정 제목입니다.")
                continue

            quote = item.get("evidence_quote")
            if not isinstance(quote, str) or len("".join(quote.split())) < MIN_QUOTE_LENGTH:
                errors.append(f"{item_id}: 원문 인용이 없거나 너무 짧습니다.")
                continue

            location = item.get("source_location")
            if not isinstance(location, dict):
                errors.append(f"{item_id}: 원문 위치가 없습니다.")
                continue

            index = resolve_item_paragraph_index(item,paragraphs,source_trace,)
            if type(index) is not int:
                errors.append(f"{item_id}: 입력 문단 위치를 확인할 수 없습니다.")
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
            if field in DATE_FIELDS and "title" in item:
                expected_title = schedule_title(field, item, paragraph_text)
                if item["title"] != expected_title:
                    errors.append(f"{item_id}: 일정 제목이 원문 목적과 일치하지 않습니다.")
    return errors


def _normalized_of(candidate: dict) -> dict:
    value = candidate.get("normalized_value")
    return value if isinstance(value, dict) else {}


def _grounded_candidates(candidates: list[dict], paragraphs: list[dict]) -> list[tuple]:
    """원문에 실제로 존재하는 후보만 (문단 번호, 원문, 정규화 값)으로 반환한다."""
    grounded = []

    for candidate in candidates:
        location = candidate.get("source_location")
        text = candidate.get("source_text")

        if (
            not isinstance(location, dict)
            or not isinstance(text, str)
            or not text.strip()
        ):
            continue

        indices = candidate.get("input_indices")
        if not (
            isinstance(indices, list)
            and indices
            and all(type(index) is int for index in indices)
        ):
            index = candidate.get("input_index")
            if type(index) is not int:
                index = _input_paragraph_index(location, text, paragraphs)
            indices = [index] if type(index) is int else []

        verify_original_location = (
            "input_indices" in candidate or type(candidate.get("input_index")) is int
        )
        for index in dict.fromkeys(indices):
            if not 0 <= index < len(paragraphs):
                continue
            if (
                verify_original_location
                and paragraphs[index].get("source_location") != location
            ):
                continue
            if not contains_text(paragraphs[index]["text"], text):
                continue
            grounded.append((index, text, _normalized_of(candidate)))

    return grounded


def _date_value_matches(
    value: dict,
    candidate_value: dict,
    *,
    policy: DateCandidatePolicy = DateCandidatePolicy.STRICT,
    allow_deadline_boundary: bool = False,
) -> bool:
    """기존 비교 규칙: 보존 속성이 같고 유형이 같거나 exact_date→time_unspecified."""
    regular_type = value.get("date_type") == candidate_value.get("date_type") or (
        candidate_value.get("date_type") == "exact_date"
        and value.get("date_type") == "time_unspecified"
    )
    regular_values = all(
        iso_equal(value.get(key), candidate_value.get(key))
        if key in {"start_iso", "end_iso"}
        else value.get(key) == candidate_value.get(key)
        for key in PRESERVED_DATE_KEYS
    )
    if regular_type and regular_values:
        return True
    return bool(
        policy == DateCandidatePolicy.REVIEW_FIRST
        and allow_deadline_boundary
        and candidate_value.get("date_type") == "open_ended"
        and candidate_value.get("start_iso") is None
        and isinstance(candidate_value.get("end_iso"), str)
        and value.get("date_type") in {"exact_date", "exact_datetime", "time_unspecified"}
        and iso_equal(value.get("start_iso"), candidate_value.get("end_iso"))
        and iso_equal(value.get("end_iso"), candidate_value.get("end_iso"))
        and all(
            value.get(key) == candidate_value.get(key)
            for key in PRESERVED_DATE_KEYS
            if key not in {"start_iso", "end_iso"}
        )
    )


def _item_paragraph_index(
    item: dict,
    paragraphs: list[dict],
    source_trace: dict[str, int] | None = None,
):
    from ai.schedule_context import resolve_item_paragraph_index

    return resolve_item_paragraph_index(
        item,
        paragraphs,
        source_trace,
    )

def _conflict_errors(
    item_id: str,
    item: dict,
    value: dict,
    paragraphs: list[dict],
    candidates: list[dict],
    *,
    allow_open_ended: bool = False,
    source_trace: dict[str, int] | None = None,
) -> list[str]:
    """충돌 날짜가 원문 후보로 확인되고 같은 제출 의무에 속하는지 검증한다."""
    conflict_values = value.get("conflict_values")

    if (
        not isinstance(conflict_values, list)
        or len(conflict_values) < 2
        or any(not isinstance(v, str) for v in conflict_values)
        or len({canonical_iso(value) for value in conflict_values})
        != len(conflict_values)
    ):
        return [f"{item_id}: 충돌 날짜 값이 올바르지 않습니다."]

    item_index = _item_paragraph_index(item, paragraphs,source_trace)

    if type(item_index) is not int:
        return [f"{item_id}: 충돌 날짜의 원문 위치가 없습니다."]

    missing, other_obligation = classify_conflict_dates(
        paragraphs,
        candidates,
        item_index,
        conflict_values,
        contains=contains_text,
        allow_open_ended=allow_open_ended,
    )

    errors = [
        f"{item_id}: 충돌 날짜 {date}의 원문 근거를 확인할 수 없습니다."
        for date in missing
    ]
    errors += [
        f"{item_id}: 충돌 날짜 {date}는 같은 모집 차수의 "
        "동일한 제출 의무에서 확인되지 않습니다."
        for date in other_obligation
    ]
    return errors


def _date_candidate_errors(
    result: dict,
    document_input: dict,
    policy: DateCandidatePolicy = DateCandidatePolicy.STRICT,
    source_trace: dict[str, int] | None = None,
) -> list[str]:
    fields = _require_result(result)
    paragraphs = _require_document(document_input)
    candidates = _require_candidates(document_input)
    errors: list[str] = []

    # 후보가 비어 있어도 건너뛰지 않는다. 후보가 없으면 아래에서
    # 모든 날짜가 근거 없음으로 실패한다. (리뷰 #4)
    grounded = _grounded_candidates(candidates, paragraphs)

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
                errors += _conflict_errors(
                    item_id,
                    item,
                    value,
                    paragraphs,
                    candidates,
                    allow_open_ended=(
                        policy == DateCandidatePolicy.REVIEW_FIRST
                        and field in {"final_deadlines", "required_actions"}
                    ),
                    source_trace = source_trace,
                )
                continue

            # 날짜 값뿐 아니라 원문 위치도 일치해야 한다.
            # 실행사항의 due_date는 해당 실행사항의 원문 위치를 기준으로 한다.
            item_index = _item_paragraph_index(
                item,
                paragraphs,
                source_trace=source_trace,
            )
            quote = item.get("evidence_quote")

            if type(item_index) is not int or not isinstance(quote, str):
                errors.append(
                    f"{item_id}: 날짜 항목의 원문 위치나 인용문이 없습니다."
                )
                continue

            references = (
                referenced_paragraphs(paragraphs, item_index)
                if field == "required_actions"
                else []
            )
            at_evidence = [
                (index, text, candidate_value)
                for index, text, candidate_value in grounded
                if (
                    index == item_index
                    and (contains_text(quote, text) or contains_text(text, quote))
                )
                or index in references
            ]

            review_reasons = item.get("review_reasons", [])
            review_first_uncertain = (
                policy == DateCandidatePolicy.REVIEW_FIRST
                and isinstance(review_reasons, list)
                and "normalization_uncertain" in review_reasons
            )
            # An unresolved value makes no date claim. Another paragraph's
            # unresolved candidate is not evidence of a location mismatch.
            if review_first_uncertain and value.get("date_type") == "ambiguous":
                continue

            same_value = [
                (index, text)
                for index, text, candidate_value in grounded
                if _date_value_matches(
                    value,
                    range_end_value(candidate_value)
                    if policy == DateCandidatePolicy.REVIEW_FIRST
                    and field in {"final_deadlines", "required_actions"}
                    and value.get("date_type") != "date_range"
                    and index == item_index and contains_text(quote, text)
                    else candidate_value,
                    policy=policy,
                    allow_deadline_boundary=field in {"final_deadlines", "required_actions"},
                )
            ]

            if not same_value:
                if review_first_uncertain and not at_evidence:
                    continue
                errors.append(
                    f"{item_id}: 날짜 후보와 추출 결과가 일치하지 않습니다."
                )
                continue

            # 같은 날짜가 여러 문단에 있어도, 항목이 인용한 문단의 후보만 인정한다.
            # 실행사항의 due_date는 그 문단이 명시적으로 참조한 문단의 후보도 인정한다.
            located = any(
                (
                    index == item_index
                    and (contains_text(quote, text) or contains_text(text, quote))
                )
                or index in references
                for index, text in same_value
            )

            if not located:
                candidate_indexes = sorted({index for index, _ in same_value})
                errors.append(
                    f"{item_id}: 같은 날짜의 후보는 있지만 원문 위치가 다릅니다. "
                    f"(항목 문단={item_index}, 후보 문단={candidate_indexes})"
                )
    return errors


# 원문에서 두 서류를 대체 관계로 연결하는 표현
# 'A 또는 B', 'A 혹은 B', 'A나 B', 'A이나 B'
_ALTERNATIVE_CONNECTOR = re.compile(r"\s*(?:,|·|/)?\s*(?:또는|혹은|이나|나)\s*")
# 'A, B 중 하나', 'A와 B 중 택1'처럼 나열 뒤에 선택 표현이 오는 경우
_LIST_CONNECTOR = re.compile(r"\s*(?:,|·|/|와|과|및)\s*")
_CHOICE_AFTER = re.compile(
    r"\s*(?:을|를|의)?\s*(?:중|가운데)\s*"
    r"(?:하나|한\s*가지|1\s*(?:부|개|종|가지)?|택\s*1)"
    r"|\s*(?:중\s*)?택\s*1"
)
# 두 서류명 사이의 최대 거리(글자 수). 멀리 떨어진 서류는 대체 관계로 보지 않는다.
_ALTERNATIVE_MAX_GAP = 12


def _is_alternative_pair(text: str, name_a: str, name_b: str) -> bool:
    """원문에서 두 서류명이 대체 표현으로 바로 연결되어 있는지 확인한다."""
    for first, second in ((name_a, name_b), (name_b, name_a)):
        for match in re.finditer(re.escape(first), text):
            end = match.end()
            next_start = text.find(second, end)

            if next_start == -1 or next_start - end > _ALTERNATIVE_MAX_GAP:
                continue

            between = text[end:next_start]

            if _ALTERNATIVE_CONNECTOR.fullmatch(between):
                return True

            if (
                _LIST_CONNECTOR.fullmatch(between)
                and _CHOICE_AFTER.match(text[next_start + len(second):])
            ):
                return True

    return False


def _document_alternative_errors(
    result: dict,
    document_input: dict,
    source_trace: dict[str, int] | None = None,
) -> list[str]:
    """대체 관계로 보이는 서류가 그룹 없이 모두 required로 추출되었는지 검사한다.

    대체 그룹이 있는 경우의 연산자·required 검사는 lint_answer가 담당한다.
    여기서는 그룹 자체가 누락되어 lint를 우회하는 경우만 잡는다. (리뷰 #9)
    """
    fields = _require_result(result)
    paragraphs = _require_document(document_input)
    by_paragraph: dict[int, list[tuple]] = {}

    for item in fields.get("required_documents", []):
        if item.get("item_status") != "present":
            continue

        normalized = item.get("normalized_value")

        if (
            not isinstance(normalized, dict)
            or normalized.get("requiredness") != "required"
            or normalized.get("alternative_group_id")
        ):
            continue

        name = normalized.get("name")
        index = _item_paragraph_index(item, paragraphs,source_trace)

        if (
            not isinstance(name, str)
            or not name.strip()
            or type(index) is not int
            or not 0 <= index < len(paragraphs)
        ):
            continue

        by_paragraph.setdefault(index, []).append(
            (item.get("item_id"), name.strip())
        )

    errors: list[str] = []

    for index, documents in by_paragraph.items():
        text = paragraphs[index]["text"]

        for i, (id_a, name_a) in enumerate(documents):
            for id_b, name_b in documents[i + 1:]:
                if _is_alternative_pair(text, name_a, name_b):
                    errors.append(
                        f"{id_a}, {id_b}: 원문에서 대체 관계로 연결된 서류가 "
                        "대체 그룹 없이 모두 required로 추출되었습니다. "
                        f"(문단={index})"
                    )

    return errors


def _document_obligation_errors(result: dict, document_input: dict, source_trace: dict[str,int] | None=None,) -> list[str]:
    """원문이 제출 의무를 부정하는데 required로 남은 서류를 찾는다. (리뷰 #2)

    normalizer는 이런 서류를 unknown과 검토 대상으로 바꾸므로, 여기서는
    어떤 경로로든 required가 남은 경우를 최종적으로 막는다.
    """
    fields = _require_result(result)
    paragraphs = _require_document(document_input)
    errors: list[str] = []

    for item in fields.get("required_documents", []):
        if item.get("item_status") != "present":
            continue

        normalized = item.get("normalized_value")
        index = _item_paragraph_index(item, paragraphs,source_trace)

        if (
            not isinstance(normalized, dict)
            or normalized.get("requiredness") != "required"
            or type(index) is not int
            or not 0 <= index < len(paragraphs)
        ):
            continue

        if contradicts_required(paragraphs[index]["text"], normalized.get("name")):
            errors.append(
                f"{item.get('item_id')}: 원문이 제출 의무를 부정하는데 "
                f"required로 추출되었습니다. (문단={index})"
            )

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


def validate_date_candidates(
    result: dict,
    document_input: dict,
    *,
    policy: DateCandidatePolicy = DateCandidatePolicy.STRICT,
) -> None:
    """원문 날짜 후보와 추출 날짜의 값·위치 일치 여부를 검증한다."""
    _raise_if_errors(
        "날짜 후보 검증 실패:",
        _date_candidate_errors(result, document_input, policy),
        "DATE_CANDIDATE_MISMATCH",
    )


def validate_document_alternatives(result: dict, document_input: dict) -> None:
    """대체 관계 서류가 그룹 없이 모두 required로 추출되지 않았는지 검증한다."""
    _raise_if_errors(
        "대체 서류 검증 실패:",
        _document_alternative_errors(result, document_input),
        "DOCUMENT_ALTERNATIVE_MISMATCH",
    )


def validate_document_obligations(result: dict, document_input: dict) -> None:
    """원문이 제출 의무를 부정하는 서류가 required로 남지 않았는지 검증한다."""
    _raise_if_errors(
        "서류 제출 의무 검증 실패:",
        _document_obligation_errors(result, document_input),
        "DOCUMENT_OBLIGATION_MISMATCH",
    )




def validate_grounding(
    result: dict,
    document_input: dict,
    *,
    date_candidate_policy: DateCandidatePolicy = DateCandidatePolicy.STRICT,
    source_trace: dict[str, int] | None = None,
) -> None:
    """원문 근거, 날짜 후보, 대체 서류, 제출 의무의 원문 일치 오류를 모아 보고한다."""

    source_errors = _source_evidence_errors(
        result,
        document_input,
        source_trace=source_trace,
    )

    date_errors = _date_candidate_errors(
        result,
        document_input,
        date_candidate_policy,
        source_trace=source_trace,
    )

    alternative_errors = _document_alternative_errors(
        result,
        document_input,
        source_trace,
    )

    obligation_errors = _document_obligation_errors(
        result,
        document_input,
        source_trace,
    )

    conflict_errors = _conflict_dependency_errors(
        result,
        _require_document(document_input),
        source_trace,
    )

    _raise_if_errors(
        "근거 검증 실패:",
        source_errors
        + date_errors
        + alternative_errors
        + obligation_errors
        + conflict_errors,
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
    issues: list[CrossFieldDiagnostic] = []

    def safe_id(value):
        if isinstance(value, str) and re.fullmatch(r"(?:EL|PER|DL|DOC|MET|ACT)-[0-9]{3,8}", value):
            return value
        return None

    def report(rule, message, item_id, related=()):
        errors.append(message)
        if len(issues) < 20:
            issues.append(CrossFieldDiagnostic(
                rule, safe_id(item_id), tuple(safe for value in related if (safe := safe_id(value)))[:10],
            ))

    all_ids: set[str] = set()
    for field_name, items in fields.items():
        for number, item in enumerate(items):
            item_id = _item_id(item, field_name, number)
            if not isinstance(item_id, str):
                report("INVALID_ITEM_ID", f"{field_name}[{number}]: item_id는 문자열이어야 합니다.", None)
                continue
            if item_id in all_ids:
                report("DUPLICATE_ITEM_ID", f"중복된 item_id 발견: {item_id}", item_id)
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
            report("INVALID_DEPENDENCY_LIST", f"{action_id}: dependency_item_ids는 배열이어야 합니다.", action_id)
            continue
        for dependency_id in dependencies:
            if not isinstance(dependency_id, str) or dependency_id not in allowed_ids:
                report(
                    "INVALID_DEPENDENCY_REFERENCE",
                    f"{action_id}: 존재하지 않거나 참조할 수 없는 ID {dependency_id!r}",
                    action_id, (dependency_id,),
                )

        due_date = normalized.get("due_date")

        # 근거가 부족한 마감에만 연결된 실행사항은 기한이 확정되지 않았으므로
        # 검토 대상이어야 한다. (리뷰 #10 후속)
        if due_date is None:
            linked = [
                deadline for deadline in deadlines
                if deadline.get("item_id") in dependencies
            ]
            unresolved = linked and not any(
                deadline.get("normalized_value") for deadline in linked
            )
            if unresolved and not action.get("review_required"):
                report(
                    "UNRESOLVED_DEADLINE_WITHOUT_REVIEW",
                    f"{action_id}: 연결된 마감이 확정되지 않았는데 "
                    "검토 대상으로 표시되지 않았습니다.",
                    action_id, (deadline["item_id"] for deadline in linked),
                )

        if due_date is not None:
            linked_deadlines = [
                deadline
                for deadline in deadlines
                if deadline.get("item_id") in dependencies
                and deadline.get("item_id") in deadline_ids
            ]

            if not linked_deadlines:
                report(
                    "DUE_DATE_WITHOUT_DEADLINE",
                    f"{action_id}: due_date가 존재하지만 "
                    "dependency_item_ids에 연결된 마감일이 없습니다.",
                    action_id, dependencies,
                )
            elif isinstance(due_date, dict):
                # 실제로 연결된 마감일의 날짜와 비교한다.
                def date_matches(deadline):
                    deadline_date = deadline.get("normalized_value")

                    if not isinstance(deadline_date, dict):
                        return False

                    # 충돌 날짜는 후보 집합을 비교한다.
                    if due_date.get("date_type") == "conflict":
                        return (
                            deadline_date.get("date_type") == "conflict"
                            and {
                                canonical_iso(value)
                                for value in due_date.get("conflict_values") or []
                            }
                            == {
                                canonical_iso(value)
                                for value in deadline_date.get("conflict_values") or []
                            }
                        )

                    # 일반 날짜와 상대기한의 공통 속성을 비교한다.
                    common_keys = (
                        "date_type",
                        "start_iso",
                        "end_iso",
                        "timezone",
                        "precision",
                    )

                    if not all(
                        iso_equal(due_date.get(key), deadline_date.get(key))
                        if key in {"start_iso", "end_iso"}
                        else due_date.get(key) == deadline_date.get(key)
                        for key in common_keys
                    ):
                        return False

                    # 상대기한은 기준 사건과 기간 정보도 일치해야 한다.
                    if due_date.get("date_type") == "relative_deadline":
                        relative_keys = (
                            "relative_to_event",
                            "offset_value",
                            "offset_unit",
                            "boundary",
                        )

                        return all(
                            due_date.get(key) == deadline_date.get(key)
                            for key in relative_keys
                        )

                    return True

                if not any(date_matches(d) for d in linked_deadlines):
                    report(
                        "DUE_DATE_DEADLINE_MISMATCH",
                        f"{action_id}: due_date가 연결된 "
                        "final_deadlines의 날짜와 일치하지 않습니다.",
                        action_id, (deadline["item_id"] for deadline in linked_deadlines),
                    )

    if errors:
        raise OutputValidationError(
            "필드 간 일관성 검증 실패:\n" + "\n".join(f"- {error}" for error in errors),
            reason="CROSS_FIELD_INCONSISTENT", cross_field_issues=tuple(issues),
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
