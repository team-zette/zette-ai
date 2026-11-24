#!/usr/bin/env python3
"""공개 합성 예시의 스키마와 공통 의미 규칙을 검증한다."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from validation_helpers import lint_answer


EVALUATION_DIR = Path(__file__).resolve().parents[1]
SCHEMA_PATH = EVALUATION_DIR / "schemas" / "answer_key.schema.json"
SYNTHETIC_NOTICE_PATH = EVALUATION_DIR / "examples" / "synthetic_notice.txt"
PROMPT_EXAMPLES_PATH = EVALUATION_DIR / "examples" / "extraction_prompt_examples.json"
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
EXAMPLES = [
    EVALUATION_DIR / "examples" / "synthetic_example.json",
    EVALUATION_DIR / "examples" / "edge_case_examples.json",
]


def assert_rejected(validator: Draft202012Validator, data: dict, label: str) -> None:
    """스키마 위반 데이터가 실제로 거부되는지 확인한다."""
    if not list(validator.iter_errors(data)):
        raise AssertionError(f"잘못된 사례가 거부되지 않음: {label}")


def assert_lint_rejected(data: dict, expected: str, label: str) -> None:
    """의미 규칙 위반 데이터가 공통 린터에서 거부되는지 확인한다."""
    errors = lint_answer(data)
    if not any(expected in error for error in errors):
        raise AssertionError(
            f"잘못된 사례가 의미 검증에서 거부되지 않음: {label} ({errors})"
        )


def validate_synthetic_evidence(data: dict) -> None:
    """모든 근거 인용문이 합성 원문에 존재하는지 확인한다."""
    notice = SYNTHETIC_NOTICE_PATH.read_text(encoding="utf-8")
    lines = notice.splitlines()
    for items in data["fields"].values():
        for item in items:
            quote = item["evidence_quote"]
            if quote is not None and quote not in notice:
                raise AssertionError(
                    f"{item['item_id']}: 합성 원문에 근거 인용문이 없음"
                )
            paragraph_index = item["source_location"]["paragraph_index"]
            if quote is not None and paragraph_index is not None:
                if paragraph_index >= len(lines) or quote not in lines[paragraph_index]:
                    raise AssertionError(
                        f"{item['item_id']}: paragraph_index와 근거 위치가 다름"
                    )


def validate_prompt_examples() -> None:
    """수작업 프롬프트 예상 응답의 구조와 입력 근거·날짜 대응을 확인한다."""
    fixture = json.loads(PROMPT_EXAMPLES_PATH.read_text(encoding="utf-8"))
    response_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["fields"],
        "properties": {"fields": SCHEMA["properties"]["fields"]},
        "$defs": SCHEMA["$defs"],
    }
    validator = Draft202012Validator(response_schema, format_checker=FormatChecker())
    date_validator = Draft202012Validator(
        {"$ref": "#/$defs/date_normalized", "$defs": SCHEMA["$defs"]},
        format_checker=FormatChecker(),
    )
    assert fixture["result_schema_version"] == SCHEMA["properties"]["schema_version"]["const"]
    assert len(fixture["examples"]) >= 3
    for case in fixture["examples"]:
        assert case["synthetic"] is True
        assert case["output_kind"] == "human_authored_expected_response"
        assert case["input"]["document_complete"] is True
        paragraphs = case["input"]["paragraphs"]

        def check_evidence(quote: str, location: dict) -> None:
            index = location["paragraph_index"]
            assert isinstance(index, int) and 0 <= index < len(paragraphs)
            assert quote in paragraphs[index]["text"], case["example_id"]
            assert location == paragraphs[index]["source_location"], case["example_id"]

        candidates = case["input"]["date_candidates"]
        for candidate in candidates:
            check_evidence(candidate["source_text"], candidate["source_location"])
            date_validator.validate(candidate["normalized_value"])
        response = case["expected_response"]
        validator.validate(response)
        assert not lint_answer(response), (case["example_id"], lint_answer(response))
        for field, items in response["fields"].items():
            for item in items:
                if item["evidence_quote"] is not None:
                    check_evidence(item["evidence_quote"], item["source_location"])
                value = item["normalized_value"]
                if field == "required_actions" and value is not None:
                    value = value["due_date"]
                elif field not in ("periods", "final_deadlines"):
                    continue
                if value is None:
                    continue
                if value["date_type"] == "conflict":
                    candidate_values = {
                        c["normalized_value"][key]
                        for c in candidates for key in ("start_iso", "end_iso")
                        if c["normalized_value"][key] is not None
                    }
                    assert set(value["conflict_values"]) <= candidate_values
                else:
                    # notes는 문맥 설명이며 날짜값과 분리한다. 날짜만 있는
                    # 후보를 마감으로 판단하면 time_unspecified로 바꿀 수 있다.
                    preserved_keys = (
                        "start_iso", "end_iso", "timezone", "precision",
                        "conflict_values", "relative_to_event", "offset_value",
                        "offset_unit", "boundary",
                    )
                    assert any(
                        all(value.get(key) == c["normalized_value"].get(key)
                            for key in preserved_keys)
                        and (
                            value["date_type"] == c["normalized_value"]["date_type"]
                            or (c["normalized_value"]["date_type"] == "exact_date"
                                and value["date_type"] == "time_unspecified")
                        )
                        for c in candidates
                    ), (case["example_id"], item["item_id"], "날짜 후보 불일치")
        print(f"PASS: prompt expected response {case['example_id']}")


def main() -> None:
    """정상 예시와 독립적인 음성 테스트를 실행한다."""
    Draft202012Validator.check_schema(SCHEMA)
    validator = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
    loaded: list[dict] = []
    for path in EXAMPLES:
        data = json.loads(path.read_text(encoding="utf-8"))
        validator.validate(data)
        lint_errors = lint_answer(data)
        if lint_errors:
            raise AssertionError(f"{path.name}: {'; '.join(lint_errors)}")
        loaded.append(data)
        print(f"PASS: {path.name}")

    validate_synthetic_evidence(loaded[0])
    print("PASS: synthetic evidence quotes")
    validate_prompt_examples()

    base = loaded[0]
    invalid = copy.deepcopy(base)
    invalid["fields"]["eligibility_conditions"][0]["normalized_value"] = None
    assert_rejected(validator, invalid, "present + normalized_value null")

    invalid = copy.deepcopy(loaded[1])
    invalid["fields"]["eligibility_conditions"][0]["normalized_value"] = {
        "subject": "x", "attribute": "x", "comparator": "unknown", "value": "x",
        "unit": None, "condition": None, "exceptions": []
    }
    assert_rejected(validator, invalid, "not_found + normalized_value present")

    invalid = copy.deepcopy(loaded[1])
    invalid["fields"]["periods"][3]["normalized_value"][
        "conflict_values"
    ] = ["2026-06-30"]
    assert_rejected(validator, invalid, "conflict candidate less than two")

    invalid = copy.deepcopy(base)
    invalid["fields"]["required_documents"][0]["item_id"] = "EL-999"
    assert_rejected(validator, invalid, "wrong field prefix")

    invalid = copy.deepcopy(base)
    relative = next(
        item for item in invalid["fields"]["final_deadlines"]
        if item["normalized_value"]["date_type"] == "relative_deadline"
    )
    del relative["normalized_value"]["offset_value"]
    assert_rejected(validator, invalid, "relative deadline without offset")

    invalid = copy.deepcopy(base)
    invalid["fields"]["required_documents"][1]["item_id"] = invalid["fields"][
        "required_documents"
    ][0]["item_id"]
    assert_lint_rejected(invalid, "중복 item_id", "동일 문서 내 중복 ID")

    invalid = copy.deepcopy(base)
    invalid["fields"]["required_actions"][0]["normalized_value"][
        "dependency_item_ids"
    ] = ["DOC-999"]
    assert_lint_rejected(invalid, "존재하지 않는 dependency", "존재하지 않는 참조")

    invalid = copy.deepcopy(base)
    invalid["fields"]["required_documents"][1]["normalized_value"][
        "bundle_operator"
    ] = "any_of"
    assert_lint_rejected(
        invalid, "번들 연산자가 일치하지 않음", "대안 번들 AND/OR 불일치"
    )

    invalid = copy.deepcopy(base)
    invalid["fields"]["periods"][0]["normalized_value"].update({
        "start_iso": "2026-09-01T10:00:00+09:00",
        "end_iso": "2026-08-31T18:00:00+09:00",
    })
    assert_lint_rejected(invalid, "시작이 종료보다 늦음", "역전된 기간")

    valid_mixed_range = copy.deepcopy(base)
    valid_mixed_range["fields"]["periods"][0]["normalized_value"].update({
        "start_iso": "2026-09-01",
        "end_iso": "2026-09-30T18:00:00+09:00",
        "precision": "minute",
    })
    if list(validator.iter_errors(valid_mixed_range)):
        raise AssertionError("혼합 날짜 형식 사례는 Schema 책임 범위를 벗어남")
    mixed_range_errors = lint_answer(valid_mixed_range)
    if mixed_range_errors:
        raise AssertionError(
            "유효한 날짜·날짜시간 혼합 기간이 거부됨: "
            f"{mixed_range_errors}"
        )

    invalid = copy.deepcopy(valid_mixed_range)
    invalid["fields"]["periods"][0]["normalized_value"].update({
        "start_iso": "2026-10-01",
        "end_iso": "2026-09-30T18:00:00+09:00",
    })
    assert_lint_rejected(
        invalid,
        "시작이 종료보다 늦음",
        "역전된 날짜·날짜시간 혼합 기간",
    )

    invalid = copy.deepcopy(base)
    invalid["fields"]["final_deadlines"][0]["normalized_value"][
        "start_iso"
    ] = "2026-02-30"
    assert_rejected(validator, invalid, "잘못된 ISO 날짜")

    comparison_validator = EVALUATION_DIR / "validators" / "validate_pipeline_comparisons.py"
    subprocess.run([sys.executable, str(comparison_validator)], check=True)

    invalid = copy.deepcopy(base)
    invalid["fields"]["final_deadlines"][0]["normalized_value"][
        "precision"
    ] = "minute"
    assert_rejected(validator, invalid, "날짜 유형과 precision 불일치")

    invalid = copy.deepcopy(base)
    invalid["fields"]["final_deadlines"][0]["normalized_value"][
        "end_iso"
    ] = "2026-11-21"
    assert_lint_rejected(
        invalid, "단일 시점의 시작·종료가 다름", "단일 시점 불일치"
    )

    invalid = copy.deepcopy(base)
    missing_item = copy.deepcopy(loaded[1]["fields"]["required_actions"][0])
    missing_item["item_id"] = "DOC-999"
    invalid["fields"]["required_documents"].append(missing_item)
    assert_lint_rejected(
        invalid,
        "배열의 유일한 항목",
        "present와 not_applicable 혼재",
    )

    invalid = copy.deepcopy(loaded[1])
    invalid["fields"]["periods"][0]["normalized_value"].update({
        "date_type": "open_ended",
        "start_iso": "banana",
        "end_iso": None,
        "precision": "month",
    })
    assert_lint_rejected(
        invalid,
        "open_ended 경계값 형식",
        "잘못된 부분 날짜",
    )

    invalid = copy.deepcopy(loaded[1])
    invalid["fields"]["periods"][3]["review_reasons"] = ["other"]
    assert_lint_rejected(
        invalid,
        "conflicting_source 검토 사유",
        "충돌 날짜 필수 검토 사유 누락",
    )

    invalid = copy.deepcopy(loaded[1])
    invalid["fields"]["required_documents"][0]["review_reasons"] = ["other"]
    assert_lint_rejected(
        invalid,
        "evidence_insufficient 검토 사유",
        "근거 부족 필수 검토 사유 누락",
    )

    invalid = copy.deepcopy(base)
    action = invalid["fields"]["required_actions"][1]
    action["normalized_value"]["due_date"].update({
        "date_type": "open_ended",
        "start_iso": "banana",
        "end_iso": None,
        "precision": "month",
        "relative_to_event": None,
        "offset_value": None,
        "offset_unit": None,
        "boundary": None,
    })
    assert_lint_rejected(
        invalid,
        "open_ended 경계값 형식",
        "행동 기한의 잘못된 부분 날짜",
    )

    invalid = copy.deepcopy(base)
    action = invalid["fields"]["required_actions"][1]
    action["normalized_value"]["due_date"].update({
        "date_type": "time_unspecified",
        "start_iso": "2026-11-10",
        "end_iso": "2026-11-10",
        "timezone": None,
        "precision": "date",
        "relative_to_event": None,
        "offset_value": None,
        "offset_unit": None,
        "boundary": None,
    })
    action["review_required"] = True
    action["review_reasons"] = ["other"]
    action["review_note"] = "음성 테스트"
    assert_lint_rejected(
        invalid,
        "date_incomplete 검토 사유",
        "행동 기한의 필수 검토 사유 누락",
    )

    print("PASS: negative schema and linter tests")


if __name__ == "__main__":
    main()
