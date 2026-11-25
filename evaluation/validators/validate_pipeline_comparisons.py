#!/usr/bin/env python3
"""A/B/C 합성 재생 fixture와 C 성공 계약 어댑터를 검증한다."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
DOCS_VALIDATORS_DIR = ROOT / "docs" / "validators"
if str(DOCS_VALIDATORS_DIR) not in sys.path:
    sys.path.insert(0, str(DOCS_VALIDATORS_DIR))

from docs.validators.validate_contract_examples import (  # noqa: E402
    validate_execution_metadata,
)
from evaluation.validators.validation_helpers import lint_answer  # noqa: E402
from evaluation.pipeline_comparison import (  # noqa: E402
    ExtractionMode,
    build_hybrid_success_validation_case,
    get_mode_run,
    validate_comparison_semantics,
)


COMPARISON_SCHEMA_PATH = ROOT / "evaluation" / "schemas" / "pipeline_comparison.schema.json"
ANSWER_SCHEMA_PATH = ROOT / "evaluation" / "schemas" / "answer_key.schema.json"
SUCCESS_SCHEMA_PATH = ROOT / "docs" / "schemas" / "analysis_success.schema.json"
FIXTURES_PATH = ROOT / "evaluation" / "examples" / "pipeline_comparison_examples.json"


def load_json(path: Path) -> Any:
    """UTF-8 JSON을 읽는다."""
    return json.loads(path.read_text(encoding="utf-8"))


def format_schema_errors(errors: list[Any]) -> list[str]:
    """jsonschema 오류를 위치가 포함된 문자열로 바꾼다."""
    messages = []
    for error in sorted(errors, key=lambda item: str(item.absolute_path)):
        location = ".".join(str(part) for part in error.absolute_path) or "$"
        messages.append(f"{location}: {error.message}")
    return messages


def build_validator(
    comparison_schema: dict[str, Any],
    answer_schema: dict[str, Any],
) -> Draft202012Validator:
    """외부 정답 스키마 참조가 연결된 비교 validator를 만든다."""
    schema_id = answer_schema.get("$id")
    if not isinstance(schema_id, str):
        raise ValueError("정답 스키마에 $id가 없습니다.")
    registry = Registry().with_resource(schema_id, Resource.from_contents(answer_schema))
    return Draft202012Validator(
        comparison_schema,
        registry=registry,
        format_checker=FormatChecker(),
    )


def validate_fixture(
    fixture: dict[str, Any],
    validator: Draft202012Validator,
    success_schema: dict[str, Any],
    answer_schema: dict[str, Any],
) -> list[str]:
    """공통 비교 계약과 동결된 V1 재생 봉투를 서로 분리해 검사한다."""
    errors = format_schema_errors(list(validator.iter_errors(fixture)))
    if errors:
        return errors
    errors.extend(validate_comparison_semantics(fixture))
    if errors:
        return errors

    success_case = build_hybrid_success_validation_case(fixture)
    if success_case["measurement_status"] != "not_measured":
        errors.append("C 성공 계약 검증 케이스는 not_measured여야 함")
        return errors
    # V1/V2 비교의 입력은 1.0.0 동결 재생 자산이다. 현재 1.1.0 운영
    # 성공 계약으로 억지 변환하지 않고, 당시의 fields 계약만 보존 검증한다.
    envelope = success_case["success_envelope"]
    if envelope.get("contract_schema_version") != "0.1.1":
        errors.append("동결 V1 봉투의 contract_schema_version이 변경됨")
    if envelope.get("result_schema_version") != "1.0.0":
        errors.append("동결 V1 봉투의 result_schema_version이 변경됨")
    fields = envelope.get("analysis_result", {}).get("fields")
    if not isinstance(fields, dict):
        errors.append("동결 V1 봉투에 fields가 없음")
    else:
        legacy_fields_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": answer_schema["properties"]["fields"]["required"],
            "properties": answer_schema["properties"]["fields"]["properties"],
            "$defs": answer_schema["$defs"],
        }
        legacy_validator = Draft202012Validator(
            legacy_fields_schema, format_checker=FormatChecker()
        )
        errors.extend(format_schema_errors(list(legacy_validator.iter_errors(fields))))
        errors.extend(lint_answer({"fields": fields}))
    errors.extend(validate_execution_metadata(envelope.get("execution_metadata", {})))
    return errors


def run_negative_tests(
    fixture: dict[str, Any],
    validator: Draft202012Validator,
) -> None:
    """A/B 성공 위장과 합성 메타데이터 드리프트가 거부되는지 검사한다."""
    invalid = copy.deepcopy(fixture)
    rule_run = get_mode_run(invalid, ExtractionMode.RULE_ONLY)
    rule_run["payload"]["status"] = "success"
    if not list(validator.iter_errors(invalid)):
        raise AssertionError("RULE_ONLY가 운영 성공 응답처럼 확장됨")

    invalid = copy.deepcopy(fixture)
    gemini_run = get_mode_run(invalid, ExtractionMode.GEMINI_ONLY)
    gemini_run["payload"]["contract_schema_version"] = "0.1.1"
    if not list(validator.iter_errors(invalid)):
        raise AssertionError("GEMINI_ONLY가 운영 성공 봉투처럼 확장됨")

    for key, value in (
        ("synthetic", False),
        ("execution_origin", "LIVE_GEMINI"),
        ("measurement_status", "measured"),
    ):
        invalid = copy.deepcopy(fixture)
        invalid[key] = value
        if not list(validator.iter_errors(invalid)):
            raise AssertionError(f"합성 재생 메타데이터 드리프트가 허용됨: {key}")

    invalid = copy.deepcopy(fixture)
    rule_run = get_mode_run(invalid, ExtractionMode.RULE_ONLY)
    rule_run["payload"]["date_candidates"][1]["candidate_id"] = (
        rule_run["payload"]["date_candidates"][0]["candidate_id"]
    )
    if not validate_comparison_semantics(invalid):
        raise AssertionError("중복 candidate_id가 허용됨")

    invalid = copy.deepcopy(fixture)
    hybrid_run = get_mode_run(invalid, ExtractionMode.HYBRID)
    records = hybrid_run["payload"]["merge_records"]
    records[1]["record_id"] = records[0]["record_id"]
    if not validate_comparison_semantics(invalid):
        raise AssertionError("중복 record_id가 허용됨")

    invalid = copy.deepcopy(fixture)
    hybrid_run = get_mode_run(invalid, ExtractionMode.HYBRID)
    record = hybrid_run["payload"]["merge_records"][0]
    record["rule_candidate_ids"] = []
    record["decision_code"] = "SOURCE_CONFLICT"
    if not validate_comparison_semantics(invalid):
        raise AssertionError("결과와 불일치하는 decision_code가 허용됨")


def main() -> int:
    """세 fixture의 비교 계약과 C 성공 계약 검증 결과를 출력한다."""
    comparison_schema = load_json(COMPARISON_SCHEMA_PATH)
    answer_schema = load_json(ANSWER_SCHEMA_PATH)
    success_schema = load_json(SUCCESS_SCHEMA_PATH)
    document = load_json(FIXTURES_PATH)
    Draft202012Validator.check_schema(comparison_schema)
    validator = build_validator(comparison_schema, answer_schema)

    fixtures = document.get("fixtures", [])
    if len(fixtures) != 3:
        print("비교 fixture 검증 실패: 대표 합성 문서는 정확히 3건이어야 합니다.")
        return 1

    fixture_ids = {fixture.get("fixture_id") for fixture in fixtures}
    expected_ids = {"multiple_schedules", "conflicting_deadlines", "missing_information"}
    if fixture_ids != expected_ids:
        print(f"비교 fixture 검증 실패: 대표 문서 ID 불일치 {sorted(fixture_ids)}")
        return 1

    for fixture in fixtures:
        errors = validate_fixture(fixture, validator, success_schema, answer_schema)
        if errors:
            print(f"비교 fixture 검증 실패: {fixture.get('fixture_id')}")
            for error in errors:
                print(f"- {error}")
            return 1
        print(f"PASS: comparison fixture {fixture['fixture_id']}")

    run_negative_tests(fixtures[0], validator)
    print("PASS: common comparison schema 3 fixtures")
    print("PASS: HYBRID success contract adapter 3 fixtures")
    print("PASS: RULE_ONLY/GEMINI_ONLY success-envelope rejection")
    print("PASS: synthetic replay metadata rejection cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
