#!/usr/bin/env python3
"""AI 실패 계약의 공개 예시와 의미 불변조건을 검증한다."""

from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from execution_metadata_helpers import validate_stage_duration_bounds


PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = PROJECT_ROOT / "docs" / "schemas" / "analysis_failure.schema.json"
ANSWER_SCHEMA_PATH = (
    PROJECT_ROOT / "evaluation" / "schemas" / "answer_key_v1.1.schema.json"
)
EXAMPLE_DIR = PROJECT_ROOT / "docs" / "examples" / "failures"
EXAMPLE_PATHS = sorted(EXAMPLE_DIR.glob("*.json"))

STAGE_ORDER = (
    "input_validation",
    "parsing",
    "ocr",
    "preprocessing",
    "inference",
    "output_validation",
)
CATEGORY_STAGE = {
    "input_validation": "input_validation",
    "parsing": "parsing",
    "ocr": "ocr",
    "inference": "inference",
    "output_validation": "output_validation",
}
EXPECTED_CATEGORY_CODES = {
    "input_validation": "INPUT_VALIDATION_FAILED",
    "parsing": "PARSING_FAILED",
    "ocr": "OCR_FAILED",
    "inference": "INFERENCE_FAILED",
    "output_validation": "OUTPUT_VALIDATION_FAILED",
    "timeout": "EXECUTION_TIMEOUT",
    "internal": "INTERNAL_ERROR",
}


def load_json(path: Path) -> dict[str, Any]:
    """UTF-8 JSON 객체를 읽는다."""
    with path.open(encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise TypeError(f"{path}의 최상위 값은 객체여야 합니다.")
    return data


def validate_failure_example(
    example: dict[str, Any],
    schema: dict[str, Any],
    answer_schema: dict[str, Any],
) -> list[str]:
    """실패 예시의 스키마와 의미 불변조건 오류를 반환한다."""
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    schema_errors = sorted(
        validator.iter_errors(example),
        key=lambda item: str(item.path),
    )
    errors = [
        f"{'.'.join(str(part) for part in error.absolute_path) or '$'}: "
        f"{error.message}"
        for error in schema_errors
    ]
    errors.extend(validate_version_alignment(example, schema, answer_schema))
    if not schema_errors:
        errors.extend(validate_failure_semantics(example))
    return errors


def validate_version_alignment(
    example: dict[str, Any],
    schema: dict[str, Any],
    answer_schema: dict[str, Any],
) -> list[str]:
    """실패 결과가 목표로 한 결과 스키마 버전의 일치를 검증한다."""
    answer_version = (
        answer_schema.get("properties", {})
        .get("schema_version", {})
        .get("const")
    )
    schema_version = (
        schema.get("properties", {})
        .get("result_schema_version", {})
        .get("const")
    )
    if example.get("result_schema_version") != schema_version or (
        schema_version != answer_version
    ):
        return ["schema_version: 실패 결과와 정답표 결과 버전이 일치하지 않음"]
    return []


def validate_failure_semantics(example: dict[str, Any]) -> list[str]:
    """오류군·실패 단계·시간 계측의 의미 일관성을 검증한다."""
    errors: list[str] = []
    error = example["error"]
    metadata = example["execution_metadata"]
    stages = metadata["stage_durations"]
    failed_stage = error["failed_stage"]
    category = error["category"]

    expected_stage = CATEGORY_STAGE.get(category)
    if expected_stage is not None and failed_stage != expected_stage:
        errors.append(
            f"error: {category} 오류의 failed_stage는 {expected_stage}여야 함"
        )

    failed_stages = [
        stage_name
        for stage_name, timing in stages.items()
        if timing["status"] == "failed"
    ]
    if failed_stages != [failed_stage]:
        errors.append("execution_metadata: failed_stage 하나만 failed여야 함")

    failed_index = STAGE_ORDER.index(failed_stage)
    for earlier_stage in STAGE_ORDER[:failed_index]:
        if stages[earlier_stage]["status"] not in {"completed", "skipped"}:
            errors.append(
                f"execution_metadata: 실패 이전 단계 {earlier_stage}는 "
                "completed 또는 skipped여야 함"
            )
    for later_stage in STAGE_ORDER[failed_index + 1 :]:
        if stages[later_stage]["status"] != "not_started":
            errors.append(
                f"execution_metadata: 실패 이후 단계 {later_stage}는 "
                "not_started여야 함"
            )

    inference_status = stages["inference"]["status"]
    inference_call_count = metadata["inference_call_count"]
    if inference_status in {"completed", "failed"} and inference_call_count == 0:
        errors.append(
            "execution_metadata: 수행된 추론 단계에는 호출 시도가 필요함"
        )
    if inference_status in {"not_started", "skipped"} and inference_call_count != 0:
        errors.append(
            "execution_metadata: 미수행 추론 단계의 호출 시도 수는 0이어야 함"
        )

    errors.extend(validate_stage_duration_bounds(metadata))

    try:
        started_at = datetime.fromisoformat(metadata["started_at"])
        failed_at = datetime.fromisoformat(metadata["failed_at"])
        if started_at > failed_at:
            errors.append("execution_metadata: 시작 시각이 실패 시각보다 늦음")
    except TypeError:
        errors.append(
            "execution_metadata: 시작·실패 시각의 UTC 오프셋 사용이 일치하지 않음"
        )
    except ValueError:
        pass

    return errors


def validate_schema_category_coverage(schema: dict[str, Any]) -> list[str]:
    """스키마가 일곱 상위 오류군과 일대일 코드를 모두 선언하는지 검사한다."""
    error_schema = schema["$defs"]["error"]
    categories = set(error_schema["properties"]["category"]["enum"])
    codes = set(error_schema["properties"]["code"]["enum"])
    if categories != set(EXPECTED_CATEGORY_CODES):
        return ["schema: 일곱 상위 오류군 선언이 계약과 일치하지 않음"]
    if codes != set(EXPECTED_CATEGORY_CODES.values()):
        return ["schema: 상위 오류 코드 선언이 계약과 일치하지 않음"]
    return []


def without_ai_execution_id(data: dict[str, Any]) -> dict[str, Any]:
    """동기·비동기 본문 비교를 위해 AI 실행 식별자만 제거한다."""
    comparable = copy.deepcopy(data)
    del comparable["request_context"]["ai_execution_id"]
    return comparable


def run_negative_tests(
    examples: list[dict[str, Any]],
    schema: dict[str, Any],
    answer_schema: dict[str, Any],
) -> None:
    """주요 오류 구조 위반이 거부되는지 확인한다."""

    def assert_invalid(candidate: dict[str, Any], label: str) -> None:
        if not validate_failure_example(candidate, schema, answer_schema):
            raise AssertionError(f"잘못된 실패 예시가 거부되지 않음: {label}")

    parsing_example = next(
        example for example in examples if example["error"]["category"] == "parsing"
    )
    timeout_example = next(
        example for example in examples if example["error"]["category"] == "timeout"
    )

    invalid = copy.deepcopy(parsing_example)
    invalid["error"]["code"] = "INTERNAL_ERROR"
    assert_invalid(invalid, "오류군과 상위 코드 불일치")

    invalid = copy.deepcopy(parsing_example)
    invalid["execution_metadata"]["stage_durations"]["parsing"][
        "status"
    ] = "completed"
    assert_invalid(invalid, "failed_stage가 failed 상태 아님")

    invalid = copy.deepcopy(parsing_example)
    invalid["execution_metadata"]["stage_durations"]["ocr"]["status"] = "failed"
    assert_invalid(invalid, "실패 단계가 두 개")

    valid_with_overhead = copy.deepcopy(parsing_example)
    valid_with_overhead["execution_metadata"]["total_duration_ms"] += 1
    if validate_failure_example(valid_with_overhead, schema, answer_schema):
        raise AssertionError("비계측 오버헤드가 있는 실패 실행시간이 거부됨")

    valid_with_overlap = copy.deepcopy(parsing_example)
    valid_with_overlap["execution_metadata"]["stage_durations"]["parsing"][
        "duration_ms"
    ] = 200
    if validate_failure_example(valid_with_overlap, schema, answer_schema):
        raise AssertionError("중첩 계측으로 단계 합계가 큰 실패 시간이 거부됨")

    invalid = copy.deepcopy(parsing_example)
    invalid["execution_metadata"]["stage_durations"]["parsing"][
        "duration_ms"
    ] = invalid["execution_metadata"]["total_duration_ms"] + 1
    assert_invalid(invalid, "단계 시간이 전체 실행시간보다 큼")

    invalid = copy.deepcopy(parsing_example)
    invalid["execution_metadata"]["failed_at"] = "2026-10-31T10:59:59+09:00"
    assert_invalid(invalid, "실패 시각이 시작보다 빠름")

    invalid = copy.deepcopy(parsing_example)
    invalid["execution_metadata"]["gemini_model_id"] = "models/gemini-example"
    assert_invalid(invalid, "추론 호출 없이 모델 ID 존재")

    invalid = copy.deepcopy(timeout_example)
    invalid["execution_metadata"]["stage_durations"]["parsing"] = {
        "status": "not_started",
        "duration_ms": 0,
    }
    invalid["execution_metadata"]["total_duration_ms"] -= 300
    assert_invalid(invalid, "실패 이전 단계가 완료되지 않음")

    invalid = copy.deepcopy(timeout_example)
    invalid["execution_metadata"]["inference_call_count"] = 0
    invalid["execution_metadata"]["gemini_model_id"] = None
    invalid["execution_metadata"]["usage_status"] = "not_available"
    invalid["execution_metadata"]["input_tokens"] = None
    assert_invalid(invalid, "실패한 추론 단계에 호출 시도 없음")

    invalid = copy.deepcopy(parsing_example)
    invalid["execution_metadata"]["inference_call_count"] = 1
    invalid["execution_metadata"]["gemini_model_id"] = "models/gemini-example"
    invalid["execution_metadata"]["usage_status"] = "not_available"
    invalid["execution_metadata"]["input_tokens"] = None
    assert_invalid(invalid, "미수행 추론 단계에 호출 시도 존재")

    for category, expected_stage in CATEGORY_STAGE.items():
        invalid = copy.deepcopy(parsing_example)
        invalid["error"]["category"] = category
        invalid["error"]["code"] = EXPECTED_CATEGORY_CODES[category]
        invalid["error"]["failed_stage"] = (
            "input_validation" if expected_stage != "input_validation" else "parsing"
        )
        assert_invalid(invalid, f"{category}와 실패 단계 불일치")


def run_category_code_matrix_tests(
    example: dict[str, Any],
    schema: dict[str, Any],
) -> None:
    """일곱 오류군과 코드의 일대일 스키마 매핑을 전수 검사한다."""
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    for category, expected_code in EXPECTED_CATEGORY_CODES.items():
        valid = copy.deepcopy(example)
        valid["error"]["category"] = category
        valid["error"]["code"] = expected_code
        if not validator.is_valid(valid):
            raise AssertionError(f"올바른 오류군·코드가 거부됨: {category}")

        for wrong_code in set(EXPECTED_CATEGORY_CODES.values()) - {expected_code}:
            invalid = copy.deepcopy(valid)
            invalid["error"]["code"] = wrong_code
            if validator.is_valid(invalid):
                raise AssertionError(
                    f"잘못된 오류군·코드가 허용됨: {category}/{wrong_code}"
                )


def main() -> int:
    """실패 예시와 음성 테스트의 검증 결과를 출력한다."""
    schema = load_json(SCHEMA_PATH)
    answer_schema = load_json(ANSWER_SCHEMA_PATH)
    Draft202012Validator.check_schema(schema)

    if not EXAMPLE_PATHS:
        print("실패 계약 예시가 없습니다.")
        return 1

    coverage_errors = validate_schema_category_coverage(schema)
    if coverage_errors:
        for error in coverage_errors:
            print(f"- {error}")
        return 1

    examples: list[dict[str, Any]] = []
    all_errors: list[str] = []
    attempt_keys: set[tuple[str, str]] = set()
    for path in EXAMPLE_PATHS:
        example = load_json(path)
        examples.append(example)
        errors = validate_failure_example(example, schema, answer_schema)
        all_errors.extend(f"{path.name}: {error}" for error in errors)

        sync_example = copy.deepcopy(example)
        sync_example["request_context"]["ai_execution_id"] = None
        all_errors.extend(
            f"{path.name}/sync: {error}"
            for error in validate_failure_example(
                sync_example,
                schema,
                answer_schema,
            )
        )
        async_example = copy.deepcopy(example)
        async_example["request_context"]["ai_execution_id"] = (
            f"ai_execution_contract_{path.stem}"
        )
        all_errors.extend(
            f"{path.name}/async: {error}"
            for error in validate_failure_example(
                async_example,
                schema,
                answer_schema,
            )
        )
        if without_ai_execution_id(sync_example) != without_ai_execution_id(
            async_example
        ):
            all_errors.append(f"{path.name}: 동기·비동기 실패 본문이 일치하지 않음")

        request_context = example.get("request_context", {})
        analysis_job_id = request_context.get("analysis_job_id")
        attempt_id = request_context.get("attempt_id")
        if isinstance(analysis_job_id, str) and isinstance(attempt_id, str):
            attempt_key = (analysis_job_id, attempt_id)
            if attempt_key in attempt_keys:
                all_errors.append(
                    f"{path.name}: analysis_job_id와 attempt_id 조합이 중복됨"
                )
            attempt_keys.add(attempt_key)

    if all_errors:
        print("실패 계약 예시 검증 실패:")
        for error in all_errors:
            print(f"- {error}")
        return 1

    run_category_code_matrix_tests(examples[0], schema)
    run_negative_tests(examples, schema, answer_schema)
    print(f"실패 계약 예시 검증 통과: {len(examples)}개")
    print(f"동기·비동기 실패 봉투 검증 통과: {len(examples) * 2}개")
    print("오류군·코드 매핑 테스트 통과: 49개")
    print("실패 계약 음성 테스트 통과: 14개")
    print("독립 실패시간 계측 호환성 테스트 통과: 2개")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
