#!/usr/bin/env python3
"""AI 입출력 계약의 공개 예시를 검증한다."""

from __future__ import annotations

import copy
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from execution_metadata_helpers import validate_stage_duration_bounds


PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = PROJECT_ROOT / "docs" / "schemas" / "analysis_success.schema.json"
EXAMPLE_PATH = PROJECT_ROOT / "docs" / "examples" / "analysis_success.json"
PROMPT_EXAMPLES_PATH = (
    PROJECT_ROOT / "evaluation" / "examples" / "extraction_prompt_examples.json"
)
ANSWER_SCHEMA_PATH = (
    PROJECT_ROOT / "evaluation" / "schemas" / "answer_key_v1.1.schema.json"
)
LEGACY_ANSWER_SCHEMA_PATH = (
    PROJECT_ROOT / "evaluation" / "schemas" / "answer_key.schema.json"
)

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from evaluation.validators.validation_helpers import lint_answer  # noqa: E402
from ai.result_contract import validate_analysis_result_semantics  # noqa: E402


def load_json(path: Path) -> dict[str, Any]:
    """UTF-8 JSON 객체를 읽는다."""
    with path.open(encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise TypeError(f"{path}의 최상위 값은 객체여야 합니다.")
    return data


def validate_success_example(
    example: dict[str, Any],
    schema: dict[str, Any],
    answer_schema: dict[str, Any],
) -> list[str]:
    """성공 예시의 스키마와 의미 불변조건 오류를 반환한다."""
    errors: list[str] = []
    answer_schema_id = answer_schema.get("$id")
    if not isinstance(answer_schema_id, str):
        return ["정답표 스키마에 $id가 없습니다."]
    legacy_schema = load_json(LEGACY_ANSWER_SCHEMA_PATH)
    legacy_schema_id = legacy_schema.get("$id")
    registry = Registry().with_resource(
        answer_schema_id,
        Resource.from_contents(answer_schema),
    )
    if isinstance(legacy_schema_id, str) and legacy_schema_id != answer_schema_id:
        registry = registry.with_resource(
            legacy_schema_id,
            Resource.from_contents(legacy_schema),
        )
    validator = Draft202012Validator(
        schema,
        registry=registry,
        format_checker=FormatChecker(),
    )

    schema_errors = sorted(
        validator.iter_errors(example),
        key=lambda item: str(item.path),
    )
    for error in schema_errors:
        location = ".".join(str(part) for part in error.absolute_path) or "$"
        errors.append(f"{location}: {error.message}")

    errors.extend(validate_version_alignment(example, schema, answer_schema))

    fields = example.get("analysis_result", {}).get("fields")
    if not schema_errors and isinstance(fields, dict):
        errors.extend(lint_answer({"fields": fields}, enforce_current_contract=True))
        errors.extend(
            validate_analysis_result_semantics(example.get("analysis_result", {}))
        )

    metadata = example.get("execution_metadata")
    if isinstance(metadata, dict):
        errors.extend(validate_execution_metadata(metadata))

    return errors


def validate_version_alignment(
    example: dict[str, Any],
    schema: dict[str, Any],
    answer_schema: dict[str, Any],
) -> list[str]:
    """성공 결과와 정답표 스키마의 버전 참조 일치를 검증한다."""
    errors: list[str] = []
    answer_schema_id = answer_schema.get("$id")
    answer_version = (
        answer_schema.get("properties", {})
        .get("schema_version", {})
        .get("const")
    )
    result_version = example.get("result_schema_version")
    schema_result_version = (
        schema.get("properties", {})
        .get("result_schema_version", {})
        .get("const")
    )
    fields_reference = (
        schema.get("properties", {})
        .get("analysis_result", {})
        .get("properties", {})
        .get("fields", {})
        .get("$ref")
    )

    if not (
        result_version == schema_result_version == answer_version
        and isinstance(answer_schema_id, str)
        and isinstance(fields_reference, str)
        and fields_reference.startswith(f"{answer_schema_id}#")
    ):
        errors.append(
            "schema_version: 결과 버전, 성공 스키마 상수, 정답표 버전 또는 "
            "정답표 $id 참조가 일치하지 않음"
        )
    return errors


def validate_execution_metadata(metadata: dict[str, Any]) -> list[str]:
    """단계 시간 범위와 실행 시각 순서를 검증한다."""
    errors = validate_stage_duration_bounds(metadata)

    started_at = metadata.get("started_at")
    completed_at = metadata.get("completed_at")
    if isinstance(started_at, str) and isinstance(completed_at, str):
        try:
            started_datetime = datetime.fromisoformat(started_at)
            completed_datetime = datetime.fromisoformat(completed_at)
            if started_datetime > completed_datetime:
                errors.append("execution_metadata: 시작 시각이 완료 시각보다 늦음")
        except TypeError:
            errors.append(
                "execution_metadata: 시작·완료 시각의 UTC 오프셋 사용이 일치하지 않음"
            )
        except ValueError:
            pass

    return errors


def run_negative_tests(
    example: dict[str, Any],
    schema: dict[str, Any],
    answer_schema: dict[str, Any],
) -> None:
    """과거 결함 사례가 오류 또는 예외 없이 거부되는지 확인한다."""

    def assert_invalid(
        candidate: dict[str, Any],
        label: str,
        candidate_answer_schema: dict[str, Any] | None = None,
    ) -> None:
        candidate_errors = validate_success_example(
            candidate,
            schema,
            candidate_answer_schema or answer_schema,
        )
        if not candidate_errors:
            raise AssertionError(f"잘못된 계약 예시가 거부되지 않음: {label}")

    invalid = copy.deepcopy(example)
    del invalid["analysis_result"]["fields"]["periods"]
    assert_invalid(invalid, "필수 배열 누락")

    invalid = copy.deepcopy(example)
    invalid["execution_metadata"]["completed_at"] = "2026-10-31T10:00:05"
    assert_invalid(invalid, "시각 UTC 오프셋 불일치")

    invalid = copy.deepcopy(example)
    missing_item = copy.deepcopy(
        invalid["analysis_result"]["fields"]["required_actions"][0]
    )
    missing_item["item_status"] = "not_applicable"
    missing_item["source_value"] = None
    missing_item["normalized_value"] = None
    missing_item["evidence_quote"] = None
    missing_item["source_location"] = {
        "locator_type": "document_scope",
        "page": None,
        "section": None,
        "paragraph_index": None,
        "table_index": None,
        "cell": None,
        "image_region": None,
        "locator_text": None,
        "location_note": "제출서류가 적용되지 않는 문서라는 음성 테스트",
    }
    missing_item["item_id"] = "DOC-999"
    invalid["analysis_result"]["fields"]["required_documents"].append(missing_item)
    assert_invalid(invalid, "present와 not_applicable 혼재")

    invalid = copy.deepcopy(example)
    deadline = invalid["analysis_result"]["fields"]["final_deadlines"][0]
    deadline["normalized_value"].update(
        {
            "date_type": "open_ended",
            "start_iso": "banana",
            "end_iso": None,
            "precision": "month",
        }
    )
    assert_invalid(invalid, "open_ended의 잘못된 부분 날짜")

    invalid = copy.deepcopy(example)
    action = invalid["analysis_result"]["fields"]["required_actions"][0]
    action["normalized_value"]["due_date"] = {
        "date_type": "open_ended",
        "start_iso": "banana",
        "end_iso": None,
        "timezone": None,
        "precision": "month",
        "conflict_values": [],
        "relative_to_event": None,
        "offset_value": None,
        "offset_unit": None,
        "boundary": None,
        "notes": None,
    }
    assert_invalid(invalid, "행동 기한의 잘못된 부분 날짜")

    invalid = copy.deepcopy(example)
    action = invalid["analysis_result"]["fields"]["required_actions"][0]
    action["normalized_value"]["due_date"] = {
        "date_type": "time_unspecified",
        "start_iso": "2026-11-10",
        "end_iso": "2026-11-10",
        "timezone": None,
        "precision": "date",
        "conflict_values": [],
        "relative_to_event": None,
        "offset_value": None,
        "offset_unit": None,
        "boundary": None,
        "notes": None,
    }
    action["review_required"] = True
    action["review_reasons"] = ["other"]
    action["review_note"] = "음성 테스트"
    assert_invalid(invalid, "행동 기한의 필수 검토 사유 누락")

    drifted_answer_schema = copy.deepcopy(answer_schema)
    drifted_answer_schema["properties"]["schema_version"]["const"] = "1.0.1"
    assert_invalid(
        example,
        "결과 스키마 버전 드리프트",
        drifted_answer_schema,
    )

    invalid = copy.deepcopy(example)
    invalid["execution_metadata"]["usage_status"] = "not_available"
    assert_invalid(invalid, "usage 미제공 상태의 토큰 수 존재")

    invalid = copy.deepcopy(example)
    invalid["execution_metadata"]["usage_status"] = "complete"
    invalid["execution_metadata"]["input_tokens"] = None
    assert_invalid(invalid, "완전한 usage 상태의 토큰 수 누락")

    valid_with_overhead = copy.deepcopy(example)
    valid_with_overhead["execution_metadata"]["total_duration_ms"] += 37
    if validate_success_example(
        valid_with_overhead,
        schema,
        answer_schema,
    ):
        raise AssertionError("비계측 오버헤드가 있는 전체 실행시간이 거부됨")

    valid_with_overlap = copy.deepcopy(example)
    valid_with_overlap["execution_metadata"]["stage_durations"]["inference"][
        "duration_ms"
    ] = 4900
    if validate_success_example(valid_with_overlap, schema, answer_schema):
        raise AssertionError("중첩 계측으로 단계 합계가 큰 실행시간이 거부됨")

    invalid = copy.deepcopy(example)
    invalid["execution_metadata"]["stage_durations"]["inference"][
        "duration_ms"
    ] = invalid["execution_metadata"]["total_duration_ms"] + 1
    assert_invalid(invalid, "단계 시간이 전체 실행시간보다 큼")


def validate_prompt_envelopes(
    example: dict[str, Any],
    schema: dict[str, Any],
    answer_schema: dict[str, Any],
) -> int:
    """수작업 예상 응답을 현재 성공 봉투로 투영해 계약 연결을 검증한다."""

    def review_evidence_for(fields: dict[str, Any]) -> list[dict[str, Any]]:
        all_items = [
            item for items in fields.values() if isinstance(items, list)
            for item in items if isinstance(item, dict)
        ]
        records = []
        for item in all_items:
            if item.get("review_required") is not True:
                continue
            quote = item.get("evidence_quote")
            location = item.get("source_location")
            if not isinstance(quote, str) or not isinstance(location, dict):
                continue
            sources = [{
                "role": "primary",
                "source_value": item.get("source_value"),
                "evidence_quote": quote,
                "source_location": copy.deepcopy(location),
            }]
            if "conflicting_source" in item.get("review_reasons", []):
                counterpart = next(
                    (
                        other for other in all_items
                        if other is not item
                        and "conflicting_source" in other.get("review_reasons", [])
                        and isinstance(other.get("evidence_quote"), str)
                        and isinstance(other.get("source_location"), dict)
                        and other["evidence_quote"] != quote
                    ),
                    None,
                )
                if counterpart is not None:
                    sources.append({
                        "role": "conflicting",
                        "source_value": counterpart.get("source_value"),
                        "evidence_quote": counterpart["evidence_quote"],
                        "source_location": copy.deepcopy(counterpart["source_location"]),
                    })
            records.append({
                "item_id": item["item_id"],
                "sources": sources,
                "unavailable_ranges": [],
            })
        return records

    fixture = load_json(PROMPT_EXAMPLES_PATH)
    count = 0
    for case in fixture["examples"]:
        for asynchronous in (False, True):
            envelope = copy.deepcopy(example)
            envelope["result_schema_version"] = "1.1.0"
            fields = copy.deepcopy(case["expected_response"]["fields"])
            envelope["analysis_result"] = {
                "fields": fields,
                "coverage": {"status": "complete", "issues": []},
                "review_evidence": review_evidence_for(fields),
            }
            envelope["request_context"]["ai_execution_id"] = (
                f"synthetic-{case['example_id']}" if asynchronous else None
            )
            # 원본 파일이나 실제 호출은 없다. 기존 합성 메타데이터를 재사용하되
            # 입력 예시가 가정하는 DOCX 유형으로 맞추고 메모리에서만 검증한다.
            envelope["file"].update({
                "original_filename": f"synthetic-{case['example_id']}.docx",
                "declared_media_type": (
                    "application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document"
                ),
                "detected_media_type": (
                    "application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document"
                ),
                "detected_file_type": "docx",
            })
            errors = validate_success_example(envelope, schema, answer_schema)
            if errors:
                raise AssertionError(f"{case['example_id']}: {'; '.join(errors)}")
            count += 1
    return count


def main() -> int:
    """계약 예시 검증 결과를 출력한다."""
    schema = load_json(SCHEMA_PATH)
    example = load_json(EXAMPLE_PATH)
    answer_schema = load_json(ANSWER_SCHEMA_PATH)
    Draft202012Validator.check_schema(schema)
    errors = validate_success_example(example, schema, answer_schema)
    if errors:
        print("계약 예시 검증 실패:")
        for error in errors:
            print(f"- {error}")
        return 1

    run_negative_tests(example, schema, answer_schema)
    prompt_count = validate_prompt_envelopes(example, schema, answer_schema)
    print("계약 예시 검증 통과: 1개")
    print("계약 음성 테스트 통과: 10개")
    print("독립 실행시간 계측 호환성 테스트 통과: 2개")
    print(f"프롬프트 예상 응답의 동기·비동기 합성 성공 봉투 통과: {prompt_count}개")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
