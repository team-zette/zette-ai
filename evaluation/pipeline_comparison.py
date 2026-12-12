"""A/B/C 합성 재생 비교 계약의 공통 타입과 성공 봉투 어댑터."""

from __future__ import annotations

import copy
import hashlib
from enum import Enum
from typing import Any

from extraction.merge_policy import MergeDecisionCode


class ExtractionMode(str, Enum):
    """평가용 파이프라인 비교 모드."""

    RULE_ONLY = "RULE_ONLY"
    GEMINI_ONLY = "GEMINI_ONLY"
    HYBRID = "HYBRID"


class ExecutionOrigin(str, Enum):
    """비교 실행 데이터가 만들어진 출처."""

    FIXTURE_REPLAY = "FIXTURE_REPLAY"
    LIVE_GEMINI = "LIVE_GEMINI"


class MeasurementStatus(str, Enum):
    """비교 결과가 실측 성능 자료인지 나타내는 상태."""

    NOT_MEASURED = "not_measured"
    MEASURED = "measured"


def get_mode_run(fixture: dict[str, Any], mode: ExtractionMode) -> dict[str, Any]:
    """비교 fixture에서 지정한 모드의 실행을 하나만 반환한다."""
    matches = [run for run in fixture.get("runs", []) if run.get("mode") == mode.value]
    if len(matches) != 1:
        raise ValueError(f"{mode.value} 실행은 정확히 하나여야 합니다.")
    return matches[0]


def validate_comparison_semantics(fixture: dict[str, Any]) -> list[str]:
    """JSON Schema만으로 표현하기 어려운 비교 불변조건을 검사한다."""
    errors: list[str] = []
    expected_modes = {mode.value for mode in ExtractionMode}
    runs = fixture.get("runs")
    if not isinstance(runs, list):
        return ["runs: 배열이어야 함"]

    modes = [run.get("mode") for run in runs if isinstance(run, dict)]
    if len(modes) != len(set(modes)) or set(modes) != expected_modes:
        errors.append("runs: RULE_ONLY, GEMINI_ONLY, HYBRID가 각각 하나씩 필요함")

    if fixture.get("execution_origin") != ExecutionOrigin.FIXTURE_REPLAY.value:
        errors.append("execution_origin: 공개 비교 fixture는 FIXTURE_REPLAY여야 함")
    if fixture.get("measurement_status") != MeasurementStatus.NOT_MEASURED.value:
        errors.append("measurement_status: fixture 재생은 not_measured여야 함")

    try:
        rule_run = get_mode_run(fixture, ExtractionMode.RULE_ONLY)
        hybrid_run = get_mode_run(fixture, ExtractionMode.HYBRID)
    except ValueError as exc:
        errors.append(str(exc))
        return errors

    candidate_ids = {
        candidate.get("candidate_id")
        for candidate in rule_run.get("payload", {}).get("date_candidates", [])
        if isinstance(candidate, dict)
    }
    candidate_id_list = [
        candidate.get("candidate_id")
        for candidate in rule_run.get("payload", {}).get("date_candidates", [])
        if isinstance(candidate, dict)
    ]
    if len(candidate_id_list) != len(candidate_ids):
        errors.append("date_candidates: candidate_id는 fixture 안에서 고유해야 함")
    hybrid_payload = hybrid_run.get("payload", {})
    fields = hybrid_payload.get("result", {}).get("fields", {})
    items_by_key = {
        (field_name, item.get("item_id")): item
        for field_name, items in fields.items()
        if isinstance(items, list)
        for item in items
        if isinstance(item, dict)
    }
    item_keys = set(items_by_key)
    record_keys: set[tuple[object, object]] = set()
    record_ids: set[object] = set()
    for record in hybrid_payload.get("merge_records", []):
        if not isinstance(record, dict):
            continue
        record_id = record.get("record_id")
        if record_id in record_ids:
            errors.append(f"merge_records: record_id는 고유해야 함 ({record_id})")
        record_ids.add(record_id)
        record_key = (record.get("field_name"), record.get("item_id"))
        if record_key in record_keys:
            errors.append(f"merge_records: 중복 항목 기록 {record_key}")
        record_keys.add(record_key)
        if record_key not in item_keys:
            errors.append(f"merge_records: 결과에 없는 항목 참조 {record_key}")
        unknown_candidates = set(record.get("rule_candidate_ids", [])) - candidate_ids
        if unknown_candidates:
            errors.append(
                "merge_records: 존재하지 않는 규칙 후보 참조 "
                f"{sorted(unknown_candidates)}"
            )
        item = items_by_key.get(record_key)
        if item is not None:
            errors.extend(_validate_decision_semantics(record, item))
    if record_keys != item_keys:
        errors.append("merge_records: C 결과의 모든 항목을 정확히 한 번 기록해야 함")

    return errors


def _validate_decision_semantics(
    record: dict[str, Any],
    item: dict[str, Any],
) -> list[str]:
    """결정 코드와 후보·최종 항목 사이의 최소 의미 불변조건을 검사한다."""
    code = record.get("decision_code")
    candidate_ids = record.get("rule_candidate_ids", [])
    item_status = item.get("item_status")
    normalized = item.get("normalized_value")
    date_value = normalized
    if record.get("field_name") == "required_actions" and isinstance(normalized, dict):
        date_value = normalized.get("due_date")
    date_type = date_value.get("date_type") if isinstance(date_value, dict) else None
    label = f"{record.get('field_name')}.{record.get('item_id')}"
    errors: list[str] = []

    if code == MergeDecisionCode.RULE_GEMINI_AGREEMENT.value:
        if not candidate_ids or item_status != "present":
            errors.append(
                f"merge_records: {label} RULE_GEMINI_AGREEMENT는 "
                "규칙 후보와 present 결과가 필요함"
            )
    elif code == MergeDecisionCode.SOURCE_CONFLICT.value:
        if len(candidate_ids) < 2 or item_status != "present" or date_type != "conflict":
            errors.append(
                f"merge_records: {label} SOURCE_CONFLICT는 복수 후보와 "
                "present conflict 날짜가 필요함"
            )
    elif code == MergeDecisionCode.NO_EXTRACTED_VALUE.value:
        if candidate_ids or item_status != "not_found":
            errors.append(
                f"merge_records: {label} NO_EXTRACTED_VALUE는 후보 없는 "
                "not_found 결과가 필요함"
            )
    elif code == MergeDecisionCode.NORMALIZATION_UNRESOLVED.value:
        unresolved_action_due_date = (
            record.get("field_name") == "required_actions"
            and item_status == "present"
            and isinstance(normalized, dict) and normalized.get("due_date") is None
            and item.get("review_required") is True
            and {"evidence_insufficient", "normalization_uncertain"}.issubset(item.get("review_reasons", []))
        )
        unresolved = item_status == "insufficient_evidence" or date_type == "ambiguous" or unresolved_action_due_date
        if not unresolved:
            errors.append(
                f"merge_records: {label} NORMALIZATION_UNRESOLVED는 "
                "근거 부족, ambiguous 또는 검토가 필요한 실행사항 기한 미확정 결과가 필요함"
            )
    elif code in {
        MergeDecisionCode.GEMINI_CONTEXT_SELECTION.value,
        MergeDecisionCode.GEMINI_ONLY_DIRECT_EVIDENCE.value,
    }:
        if candidate_ids or item_status != "present":
            errors.append(
                f"merge_records: {label} {code}은 후보 없는 present 결과가 필요함"
            )
    return errors


def build_hybrid_success_validation_case(fixture: dict[str, Any]) -> dict[str, Any]:
    """C payload와 합성 출처를 보존한 성공 계약 검증 케이스를 만든다.

    ``success_envelope`` 내부의 시각·단계 시간·usage는 실제 호출 계측값이 아니다.
    봉투를 평가 컨텍스트에서 분리해 운영 결과나 성능 집계에 사용하면 안 된다.
    """
    if fixture.get("synthetic") is not True:
        raise ValueError("성공 봉투 어댑터는 합성 fixture에만 사용할 수 있습니다.")
    if fixture.get("execution_origin") != ExecutionOrigin.FIXTURE_REPLAY.value:
        raise ValueError("성공 봉투 어댑터는 FIXTURE_REPLAY에만 사용할 수 있습니다.")
    if fixture.get("measurement_status") != MeasurementStatus.NOT_MEASURED.value:
        raise ValueError("성공 봉투 어댑터는 not_measured fixture에만 사용할 수 있습니다.")
    if fixture.get("document_complete") is not True:
        raise ValueError("완전하지 않은 문서는 성공 봉투로 변환할 수 없습니다.")

    run = get_mode_run(fixture, ExtractionMode.HYBRID)
    payload = run.get("payload", {})
    if payload.get("payload_type") != "hybrid_result":
        raise ValueError("HYBRID payload_type은 hybrid_result여야 합니다.")

    fixture_id = fixture["fixture_id"]
    versions = fixture["versions"]
    digest = hashlib.sha256(f"synthetic-replay:{fixture_id}".encode()).hexdigest()
    stage_durations = {
        stage: {"status": "completed", "duration_ms": 0}
        for stage in (
            "input_validation",
            "parsing",
            "preprocessing",
            "inference",
            "output_validation",
        )
    }
    stage_durations["ocr"] = {"status": "skipped", "duration_ms": 0}

    success_envelope = {
        "contract_schema_version": "0.1.1",
        "result_schema_version": versions["result_schema_version"],
        "status": "success",
        "request_context": {
            "analysis_job_id": f"synthetic-replay-{fixture_id}",
            "attempt_id": f"synthetic-replay-{fixture_id}-01",
            "ai_execution_id": None,
        },
        "file": {
            "original_filename": f"synthetic-{fixture_id}.docx",
            "declared_media_type": (
                "application/vnd.openxmlformats-officedocument."
                "wordprocessingml.document"
            ),
            "detected_file_type": "docx",
            "detected_media_type": (
                "application/vnd.openxmlformats-officedocument."
                "wordprocessingml.document"
            ),
            "sha256": digest,
        },
        "analysis_result": copy.deepcopy(payload["result"]),
        "execution_metadata": {
            "analysis_version": versions["analysis_version"],
            "gemini_model_id": "synthetic-replay/not-a-live-model",
            "preprocessing_version": versions["preprocessing_version"],
            "inference_call_count": 1,
            "usage_status": "not_available",
            "input_tokens": None,
            "started_at": "2026-11-14T00:00:00+09:00",
            "completed_at": "2026-11-14T00:00:00+09:00",
            "total_duration_ms": 0,
            "stage_durations": stage_durations,
        },
    }
    return {
        "synthetic": True,
        "execution_origin": ExecutionOrigin.FIXTURE_REPLAY.value,
        "measurement_status": MeasurementStatus.NOT_MEASURED.value,
        "success_envelope": success_envelope,
    }
