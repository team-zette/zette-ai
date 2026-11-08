import json
from copy import deepcopy
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.extraction_validator import validate_grounding, validate_cross_field_consistency
from evaluation.validators.validation_helpers import lint_answer

ROOT = Path(__file__).resolve().parents[1]


def main():
    examples = json.loads((ROOT / "evaluation/examples/extraction_prompt_examples.json").read_text(encoding="utf-8"))["examples"]
    schema = json.loads((ROOT / "evaluation/schemas/answer_key.schema.json").read_text(encoding="utf-8"))
    extraction_schema = {
        "type": "object", "additionalProperties": False,
        "required": ["fields"], "properties": {"fields": schema["properties"]["fields"]},
        "$defs": schema["$defs"],
    }
    validator = Draft202012Validator(extraction_schema, format_checker=FormatChecker())

    for example in examples:
        expected = example["expected_response"]["fields"]
        paragraphs = example["input"]["paragraphs"]
        intermediate = {"fields": {}}
        for field in FIELDS:
            intermediate["fields"][field] = []
            for item in expected[field]:
                if item["item_status"] == "not_found":
                    continue
                idx = item["source_location"]["paragraph_index"]
                assert isinstance(idx, int)
                assert item["evidence_quote"] in paragraphs[idx]["text"]
                intermediate["fields"][field].append({
                    "item_status": item["item_status"],
                    "paragraph_index": idx,
                    "evidence_quote": item["evidence_quote"],
                    "source_value": item["source_value"],
                    "normalized_value": deepcopy(item["normalized_value"]),
                    "review_reasons": deepcopy(item["review_reasons"]),
                    "review_note": item["review_note"],
                })
        result = normalize_extraction(intermediate, example["input"])
        errors = list(validator.iter_errors(result))
        if errors:
            raise AssertionError(f"{example['example_id']} schema: {errors[0].message}")
        lint_errors = lint_answer(result)
        if lint_errors:
            raise AssertionError(f"{example['example_id']} lint: {lint_errors}")
        validate_grounding(result, example["input"])
        validate_cross_field_consistency(result)
        print(f"PASS: {example['example_id']} 중간 JSON → 최종 스키마")

    # 근거가 없는 정보는 자동 보완하지 않는지 검사
    example = examples[0]
    bad = {"fields": {field: [] for field in FIELDS}}
    bad["fields"]["required_actions"] = [{
        "item_status": "present", "paragraph_index": 0,
        "evidence_quote": "원문에 없는 문장", "normalized_value": {"action": "제출", "timing_relation": "unknown"},
    }]
    try:
        normalize_extraction(bad, example["input"])
    except ValueError:
        print("PASS: 원문에 없는 인용 거부")
    else:
        raise AssertionError("원문에 없는 인용을 허용했습니다")

def test_relative_deadline_recovery():
    """상대적 마감일의 후보 기반 복구 및 안전성 검사."""
    from ai.extraction_normalizer import _align_date_with_candidates
    from ai.extraction_errors import OutputValidationError

    quote = "선정자는 선정 통보 후 5일 이내에 참여 의사를 확인해야 합니다."

    expected = {
        "date_type": "relative_deadline",
        "start_iso": None,
        "end_iso": None,
        "precision": "date",
        "relative_to_event": "선정 통보",
        "offset_value": 5,
        "offset_unit": "day",
        "boundary": "within",
    }

    document = {
        "date_candidates": [{
            "source_text": quote,
            "source_location": {"paragraph_index": 7},
            "normalized_value": expected,
        }]
    }

    missing = {
        "date_type": "relative_deadline",
        "start_iso": None,
        "end_iso": None,
        "precision": "date",
        "relative_to_event": None,
        "offset_value": None,
        "offset_unit": None,
        "boundary": None,
    }

    # 1. 원문과 위치가 일치하면 누락된 정보 복구
    result = _align_date_with_candidates(
        missing, quote, 7, document, "test"
    )

    for key in ("relative_to_event", "offset_value", "offset_unit", "boundary"):
        assert result[key] == expected[key], f"{key} 복구 실패"

    print("PASS: 상대적 마감일 정보 복구")

    # 2. Gemini 값과 후보 값이 충돌하면 오류 발생
    conflicting = deepcopy(missing)
    conflicting["offset_value"] = 10

    try:
        _align_date_with_candidates(
            conflicting, quote, 7, document, "test"
        )
    except OutputValidationError:
        print("PASS: 상대적 마감일 값 충돌 거부")
    else:
        raise AssertionError("상충하는 상대적 마감일을 허용했습니다")

    # 3. 일치하는 후보가 없으면 임의로 정보 생성하지 않음
    unmatched = _align_date_with_candidates(
        missing, quote, 99, document, "test"
    )

    for key in ("relative_to_event", "offset_value", "offset_unit", "boundary"):
        assert unmatched[key] is None, f"{key}에 근거 없는 값이 생성됨"

    print("PASS: 일치 후보가 없으면 정보 생성하지 않음")


def test_action_source_repair():
    """행동 항목의 source_value 복구 조건 검사."""
    from ai.gemini_extractor import (
        load_example,
        repair_document_quotes,
    )

    document = load_example("multiple_schedules")["input"]
    quote = document["paragraphs"][5]["text"]

    base = {
        "fields": {
            "required_actions": [{
                "paragraph_index": 5,
                "source_value": "신청서 제출",
                "evidence_quote": quote,
                "normalized_value": {"action": "신청서 제출"},
            }]
        }
    }

    # 정상 인용문은 source_value 복구
    valid = deepcopy(base)
    repair_document_quotes(valid, document)
    assert valid["fields"]["required_actions"][0]["source_value"] == quote
    print("PASS: 행동 항목 source_value 복구")

    # 원문에 없는 인용문은 복구 금지
    invalid_quote = deepcopy(base)
    invalid_quote["fields"]["required_actions"][0]["evidence_quote"] = (
        "원문에 없는 문장"
    )
    repair_document_quotes(invalid_quote, document)
    assert (
        invalid_quote["fields"]["required_actions"][0]["source_value"]
        == "신청서 제출"
    )
    print("PASS: 원문에 없는 인용문 복구 거부")

    # 잘못된 문단 위치는 복구 금지
    invalid_index = deepcopy(base)
    invalid_index["fields"]["required_actions"][0]["paragraph_index"] = 999
    repair_document_quotes(invalid_index, document)
    assert (
        invalid_index["fields"]["required_actions"][0]["source_value"]
        == "신청서 제출"
    )
    print("PASS: 잘못된 문단 위치 복구 거부")


def test_review_reason_alias():
    """검토 사유 별칭 변환 및 알 수 없는 값 거부 검사."""
    from ai.gemini_extractor import (
        load_example,
        load_output_schema,
    )
    from ai.extraction_normalizer import normalize_extraction
    from jsonschema import Draft202012Validator, FormatChecker

    document = load_example("conflicting_deadlines")["input"]
    fields = {
        field: []
        for field in FIELDS
    }

    fields["final_deadlines"] = [{
        "item_status": "present",
        "paragraph_index": 4,
        "source_value": "2027년 5월 11일 18:00까지",
        "evidence_quote": document["paragraphs"][4]["text"],
        "normalized_value": {
            "date_type": "exact_datetime",
            "start_iso": "2027-05-11T18:00:00+09:00",
            "end_iso": "2027-05-11T18:00:00+09:00",
            "precision": "minute",
        },
        "review_reasons": ["conflict"],
        "review_note": "본문과 일정 안내의 마감 기한이 상충합니다.",
    }]

    validator = Draft202012Validator(
        load_output_schema(),
        format_checker=FormatChecker(),
    )

    # 공식 검토 사유로 변환되는지 확인
    result = normalize_extraction({"fields": fields}, document)
    reasons = result["fields"]["final_deadlines"][0]["review_reasons"]

    assert reasons == ["conflicting_source"]
    assert not list(validator.iter_errors(result))
    print("PASS: conflict → conflicting_source 변환")

    # 알 수 없는 검토 사유는 통과하면 안 됨
    invalid = deepcopy(fields)
    invalid["final_deadlines"][0]["review_reasons"] = [
        "unknown_review_reason"
    ]

    invalid_result = normalize_extraction(
        {"fields": invalid},
        document,
    )

    assert list(validator.iter_errors(invalid_result))
    print("PASS: 알 수 없는 검토 사유 거부")


if __name__ == "__main__":
    main()
    test_relative_deadline_recovery()
    test_action_source_repair()
    test_review_reason_alias()
