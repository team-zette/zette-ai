#!/usr/bin/env python3
"""정답표 예시와 최종 데이터셋이 공유하는 스키마 외 의미 검증."""

from __future__ import annotations

import re
from datetime import date, datetime


FIELD_PREFIXES = {
    "eligibility_conditions": "EL-",
    "periods": "PER-",
    "final_deadlines": "DL-",
    "required_documents": "DOC-",
    "application_methods": "MET-",
    "required_actions": "ACT-",
}
SINGLE_POINT_DATE_TYPES = {"exact_date", "exact_datetime", "time_unspecified"}
REQUIRED_REVIEW_REASONS = {
    "time_unspecified": {"date_incomplete"},
    "ambiguous": {
        "ambiguous_source",
        "date_incomplete",
        "missing_context",
        "normalization_uncertain",
    },
    "conflict": {"conflicting_source"},
}
YEAR_PATTERN = re.compile(r"^[0-9]{4}$")
MONTH_PATTERN = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")


def lint_answer(
    data: dict,
    *,
    enforce_current_contract: bool = False,
) -> list[str]:
    """JSON Schema만으로 강제하기 어려운 문서 내부 불변조건을 검사한다.

    ``1.0.0`` 동결 평가 자산은 당시의 not_found 검토 표현을 보존한다.
    현재 운영 결과만 1.1.0의 not_found·unverified 의미 규칙을 강제한다.
    """
    errors: list[str] = []
    ids: list[str] = []
    fields = data["fields"]

    for field_name, expected_prefix in FIELD_PREFIXES.items():
        items = fields[field_name]
        not_applicable_items = [
            item for item in items if item["item_status"] == "not_applicable"
        ]
        if not_applicable_items and len(items) != 1:
            errors.append(
                f"{field_name}: not_applicable은 배열의 유일한 항목이어야 함"
            )
        if len(items) > 1:
            for item in items:
                if item["item_status"] != "not_found":
                    continue
                location_note = item["source_location"].get("location_note")
                if not isinstance(location_note, str) or not location_note.strip():
                    errors.append(
                        f"{field_name}: 다른 항목과 공존하는 not_found에는 "
                        "누락 범위 location_note가 필요함"
                    )

        for item in items:
            item_id = item["item_id"]
            ids.append(item_id)
            if not item_id.startswith(expected_prefix):
                errors.append(f"{field_name}: {item_id}는 {expected_prefix} 접두어가 아님")
            if enforce_current_contract and item["item_status"] == "not_found":
                if item.get("review_required") is not False:
                    errors.append(f"{item_id}: not_found는 review_required=false여야 함")
                if item.get("review_reasons"):
                    errors.append(f"{item_id}: not_found에는 검토 사유가 있으면 안 됨")
                if item.get("review_note") is not None:
                    errors.append(f"{item_id}: not_found의 review_note는 null이어야 함")
            if enforce_current_contract and item["item_status"] == "unverified":
                if item.get("source_value") is not None or item.get("evidence_quote") is not None:
                    errors.append(f"{item_id}: unverified는 값과 인용을 보존하면 안 됨")
                if item.get("normalized_value") is not None:
                    errors.append(f"{item_id}: unverified의 normalized_value는 null이어야 함")
                if item.get("review_required") is not True:
                    errors.append(f"{item_id}: unverified는 검토가 필수임")
                if "incomplete_coverage" not in item.get("review_reasons", []):
                    errors.append(f"{item_id}: unverified에는 incomplete_coverage가 필요함")
    if len(ids) != len(set(ids)):
        errors.append("문서 안에 중복 item_id가 있음")

    id_set = set(ids)
    for item in fields["required_actions"]:
        normalized = item.get("normalized_value")
        if not normalized:
            continue
        for dependency in normalized["dependency_item_ids"]:
            if dependency not in id_set:
                errors.append(f"{item['item_id']}: 존재하지 않는 dependency {dependency}")

    grouped: dict[str, list[dict]] = {}
    for item in fields["required_documents"]:
        normalized = item.get("normalized_value")
        if normalized and normalized.get("alternative_group_id"):
            grouped.setdefault(
                normalized["alternative_group_id"],
                [],
            ).append(normalized)
    for group_id, items in grouped.items():
        set_operators = {x["alternative_set_operator"] for x in items}
        if len(set_operators) != 1:
            errors.append(f"{group_id}: 대안 세트 연산자가 일치하지 않음")
        if set_operators == {"any_of"}:
            for item in items:
                if item["requiredness"] == "required":
                    errors.append(
                        f"{group_id}: any_of 대안의 개별 서류가 required로 표시됨"
                    )

        bundles: dict[str, list[dict]] = {}
        for item in items:
            bundles.setdefault(item["alternative_bundle_id"], []).append(item)
        for bundle_id, bundle_items in bundles.items():
            if len({x["bundle_operator"] for x in bundle_items}) != 1:
                errors.append(f"{group_id}/{bundle_id}: 번들 연산자가 일치하지 않음")
            clauses: dict[str, list[dict]] = {}
            for item in bundle_items:
                clauses.setdefault(item["alternative_clause_id"], []).append(item)
            for clause_id, clause_items in clauses.items():
                if len({x["clause_operator"] for x in clause_items}) != 1:
                    errors.append(
                        f"{group_id}/{bundle_id}/{clause_id}: "
                        "절 연산자가 일치하지 않음"
                    )

    for field_name in ("periods", "final_deadlines"):
        for item in fields[field_name]:
            value = item.get("normalized_value")
            if not value:
                continue
            errors.extend(
                lint_date_value(
                    item["item_id"],
                    value,
                    item["review_reasons"],
                )
            )

    for item in fields["required_actions"]:
        normalized = item.get("normalized_value")
        if not normalized or normalized.get("due_date") is None:
            continue
        errors.extend(
            lint_date_value(
                item["item_id"],
                normalized["due_date"],
                item["review_reasons"],
            )
        )

    for field_name, items in fields.items():
        for item in items:
            if (
                item["item_status"] == "insufficient_evidence"
                and "evidence_insufficient" not in item["review_reasons"]
            ):
                errors.append(
                    f"{item['item_id']}: insufficient_evidence에는 "
                    "evidence_insufficient 검토 사유가 필요함"
                )
    return errors


def lint_date_value(
    item_id: str,
    value: dict,
    review_reasons: list[str],
) -> list[str]:
    """날짜 정규화값과 검토 사유의 공통 의미 오류를 반환한다."""
    errors: list[str] = []
    date_type = value["date_type"]
    required_reasons = REQUIRED_REVIEW_REASONS.get(date_type)
    if required_reasons and not required_reasons.intersection(review_reasons):
        expected = " 또는 ".join(sorted(required_reasons))
        errors.append(
            f"{item_id}: {date_type}에는 {expected} 검토 사유가 필요함"
        )

    start, end = value.get("start_iso"), value.get("end_iso")
    precision = value.get("precision")
    if date_type == "open_ended":
        boundary_value = start if start is not None else end
        if not is_valid_partial_or_iso_date(boundary_value, precision):
            errors.append(
                f"{item_id}: open_ended 경계값 형식이 precision과 일치하지 않음"
            )
    elif date_type == "date_range":
        parsed_boundaries = [
            parse_date_range_boundary(boundary)
            for boundary in (start, end)
            if boundary is not None
        ]
        if len(parsed_boundaries) != sum(
            boundary is not None for boundary in (start, end)
        ):
            errors.append(f"{item_id}: 기간 경계가 올바른 ISO 날짜·시각이 아님")
        elif parsed_boundaries:
            has_datetime = any(
                isinstance(boundary, datetime) for boundary in parsed_boundaries
            )
            expected_precision = "minute" if has_datetime else "date"
            if precision != expected_precision:
                errors.append(
                    f"{item_id}: date_range 형식이 precision과 일치하지 않음"
                )
    else:
        for boundary_name, boundary_value in (
            ("start_iso", start),
            ("end_iso", end),
        ):
            if boundary_value is not None and not is_valid_partial_or_iso_date(
                boundary_value,
                precision,
            ):
                errors.append(
                    f"{item_id}: {boundary_name} 형식이 precision과 일치하지 않음"
                )

    if start is None or end is None:
        return errors

    if date_type == "date_range":
        parsed_start = parse_date_range_boundary(start)
        parsed_end = parse_date_range_boundary(end)
        if parsed_start is not None and parsed_end is not None:
            if isinstance(parsed_start, datetime) != isinstance(
                parsed_end,
                datetime,
            ):
                comparable_start = (
                    parsed_start.date()
                    if isinstance(parsed_start, datetime)
                    else parsed_start
                )
                comparable_end = (
                    parsed_end.date()
                    if isinstance(parsed_end, datetime)
                    else parsed_end
                )
            else:
                comparable_start = parsed_start
                comparable_end = parsed_end
            if comparable_start > comparable_end:
                errors.append(f"{item_id}: 시작이 종료보다 늦음")
    elif is_valid_partial_or_iso_date(
        start,
        precision,
    ) and is_valid_partial_or_iso_date(end, precision):
        parsed_start = parse_temporal_value(start, precision)
        parsed_end = parse_temporal_value(end, precision)
        if parsed_start > parsed_end:
            errors.append(f"{item_id}: 시작이 종료보다 늦음")
    if date_type in SINGLE_POINT_DATE_TYPES and start != end:
        errors.append(f"{item_id}: 단일 시점의 시작·종료가 다름")
    return errors


def parse_temporal_value(value: str, precision: object) -> date | datetime:
    """검증된 ISO 값을 정밀도에 맞는 비교 가능한 객체로 변환한다."""
    if precision == "date":
        return date.fromisoformat(value)
    if precision == "minute":
        return datetime.fromisoformat(value)
    if precision == "month":
        return date.fromisoformat(f"{value}-01")
    if precision == "year":
        return date(int(value), 1, 1)
    raise ValueError(f"비교할 수 없는 날짜 정밀도: {precision}")


def parse_date_range_boundary(value: str) -> date | datetime | None:
    """기간 경계를 날짜 또는 오프셋 포함 날짜·시간으로 해석한다."""
    try:
        return date.fromisoformat(value)
    except ValueError:
        pass

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def is_valid_partial_or_iso_date(value: object, precision: object) -> bool:
    """정밀도에 맞는 부분 날짜 또는 ISO 날짜·시각인지 확인한다."""
    if not isinstance(value, str) or not isinstance(precision, str):
        return False
    if precision == "year":
        return YEAR_PATTERN.fullmatch(value) is not None
    if precision == "month":
        return MONTH_PATTERN.fullmatch(value) is not None
    if precision == "date":
        try:
            date.fromisoformat(value)
        except ValueError:
            return False
        return True
    if precision == "minute":
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return False
        return parsed.tzinfo is not None
    return False
