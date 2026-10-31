#!/usr/bin/env python3
"""정답표 예시와 최종 데이터셋이 공유하는 스키마 외 의미 검증."""

from __future__ import annotations

from datetime import datetime


FIELD_PREFIXES = {
    "eligibility_conditions": "EL-",
    "periods": "PER-",
    "final_deadlines": "DL-",
    "required_documents": "DOC-",
    "application_methods": "MET-",
    "required_actions": "ACT-",
}
SINGLE_POINT_DATE_TYPES = {"exact_date", "exact_datetime", "time_unspecified"}


def lint_answer(data: dict) -> list[str]:
    """JSON Schema만으로 강제하기 어려운 문서 내부 불변조건을 검사한다."""
    errors: list[str] = []
    ids: list[str] = []
    fields = data["fields"]

    for field_name, expected_prefix in FIELD_PREFIXES.items():
        for item in fields[field_name]:
            item_id = item["item_id"]
            ids.append(item_id)
            if not item_id.startswith(expected_prefix):
                errors.append(f"{field_name}: {item_id}는 {expected_prefix} 접두어가 아님")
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
            grouped.setdefault(normalized["alternative_group_id"], []).append(normalized)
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
            start, end = value.get("start_iso"), value.get("end_iso")
            if not (start and end):
                continue
            try:
                parsed_start = datetime.fromisoformat(start)
                parsed_end = datetime.fromisoformat(end)
                if parsed_start > parsed_end:
                    errors.append(f"{item['item_id']}: 시작이 종료보다 늦음")
            except (TypeError, ValueError):
                pass
            if value["date_type"] in SINGLE_POINT_DATE_TYPES and start != end:
                errors.append(f"{item['item_id']}: 단일 시점의 시작·종료가 다름")
    return errors
