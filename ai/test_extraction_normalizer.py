import json
from copy import deepcopy
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.extraction_validator import validate_grounding, validate_cross_field_consistency
from evaluation.validators.validation_helpers import lint_answer
from ai.extraction_errors import OutputValidationError
from ai.extraction_errors import ExtractionInputError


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

        # 3. 일치하는 후보가 없으면 검증되지 않은 날짜를 거부
    try:
        _align_date_with_candidates(
            missing, quote, 99, document, "test"
        )
    except OutputValidationError as exc:
        assert exc.reason == "UNVERIFIED_DATE_CANDIDATE"
        print("PASS: 일치 후보가 없는 상대적 마감일 거부")
    else:
        raise AssertionError(
            "일치하는 후보가 없는데도 상대적 마감일을 허용했습니다."
        )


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

def test_rejects_document_quote_that_reverses_obligation():
    """원문의 부정 표현과 반대되는 인용은 거부한다."""

    document_input = {
    "document_complete": True,
    "paragraphs": [
        {
                    "text": "신분증은 제출하지 않아도 됩니다.",
                    "source_location": {
                        "paragraph_index": 0
                    }
                }
            ],
            "date_candidates": [],
        }

    intermediate = {
        "fields": {field: [] for field in FIELDS}
    }

    intermediate["fields"]["required_documents"] = [{
        "item_status": "present",
        "paragraph_index": 0,
        "evidence_quote": "신분증은 반드시 제출해야 합니다.",
        "source_value": "신분증",
        "normalized_value": {
            "name": "신분증",
            "requiredness": "required",
        },
        "review_reasons": [],
        "review_note": None,
    }]

    try:
        normalize_extraction(intermediate, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "QUOTE_NOT_IN_SOURCE"
    else:
        raise AssertionError("원문과 반대 의미의 인용이 허용되었습니다.")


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

def test_separate_recruitment_deadlines():
    """서로 다른 모집 차수의 마감일을 충돌로 묶지 않는지 검증한다."""

    examples = json.loads(
        (ROOT / "evaluation/examples/extraction_prompt_examples.json")
        .read_text(encoding="utf-8")
    )["examples"]

    # 기존 정상 문서의 입력 형식을 재사용한다.
    example = next(
        e for e in examples
        if e["example_id"] == "conflicting_deadlines"
    )
    document_input = deepcopy(example["input"])

    # 기존 문단 위치와 source_location 구조를 유지하면서
    # 서로 다른 모집 차수의 제목을 추가한다.
    document_input["paragraphs"][1]["text"] = "1차 모집"
    document_input["paragraphs"][2]["text"] = (
        "신청자는 2027년 5월 10일 17:00까지 신청서를 제출해야 합니다."
    )
    document_input["paragraphs"][3]["text"] = "2차 모집"
    document_input["paragraphs"][4]["text"] = (
        "신청자는 2027년 5월 11일 18:00까지 신청서를 제출해야 합니다."
    )
    document_input["paragraphs"][5]["text"] = (
        "1차 모집과 2차 모집은 별도로 진행됩니다."
    )

    # 날짜 후보의 원문과 문단 위치도 수정한다.
    for candidate in document_input["date_candidates"]:
        index = candidate["source_location"]["paragraph_index"]
        candidate["source_text"] = document_input["paragraphs"][index]["text"]

    intermediate = {
        "fields": {field: [] for field in FIELDS}
    }

    for index, iso in [
        (2, "2027-05-10T17:00:00+09:00"),
        (4, "2027-05-11T18:00:00+09:00"),
    ]:
        quote = document_input["paragraphs"][index]["text"]
        intermediate["fields"]["final_deadlines"].append({
            "item_status": "present",
            "paragraph_index": index,
            "evidence_quote": quote,
            "source_value": quote,
            "normalized_value": {
                "date_type": "exact_datetime",
                "start_iso": iso,
                "end_iso": iso,
                "timezone": "Asia/Seoul",
                "precision": "minute",
            },
            "review_reasons": [],
            "review_note": None,
        })

    result = normalize_extraction(intermediate, document_input)
    deadlines = result["fields"]["final_deadlines"]

    assert len(deadlines) == 2

    for deadline in deadlines:
        assert deadline["normalized_value"]["date_type"] != "conflict", (
            "서로 다른 모집 차수의 마감일이 충돌로 처리되었습니다."
        )

    print("PASS: 서로 다른 모집 차수의 마감일 분리")


def test_missing_date_candidates_rejected():
    """날짜 후보가 없으면 추출 날짜를 확정하지 않는다."""

    examples = json.loads(
        (ROOT / "evaluation/examples/extraction_prompt_examples.json")
        .read_text(encoding="utf-8")
    )["examples"]

    example = next(
        e for e in examples
        if e["example_id"] == "conflicting_deadlines"
    )

    document_input = deepcopy(example["input"])
    document_input["date_candidates"] = []

    intermediate = {
        "fields": {field: [] for field in FIELDS}
    }

    quote = document_input["paragraphs"][2]["text"]

    intermediate["fields"]["final_deadlines"] = [{
        "item_status": "present",
        "paragraph_index": 2,
        "evidence_quote": quote,
        "source_value": quote,
        "normalized_value": {
            "date_type": "exact_datetime",
            "start_iso": "2027-05-10T17:00:00+09:00",
            "end_iso": "2027-05-10T17:00:00+09:00",
            "timezone": "Asia/Seoul",
            "precision": "minute",
        },
        "review_reasons": [],
        "review_note": None,
    }]

    try:
        normalize_extraction(intermediate, document_input)
    except OutputValidationError:
        print("PASS: 날짜 후보가 없을 때 추출 날짜 거부")
        return

    raise AssertionError(
        "날짜 후보가 없는데도 추출 날짜가 확정되었습니다."
    )
def test_unverified_conflict_dates_rejected():
    """날짜 후보에 없는 충돌 날짜를 거부하는지 검증한다."""
    from ai.extraction_normalizer import _resolve_conflicting_dates
    from ai.extraction_errors import OutputValidationError

    examples = json.loads(
        (ROOT / "evaluation/examples/extraction_prompt_examples.json")
        .read_text(encoding="utf-8")
    )["examples"]

    example = next(
        e for e in examples
        if e["example_id"] == "conflicting_deadlines"
    )

    document_input = deepcopy(example["input"])

    # 실제 후보에는 5월 10일과 5월 11일만 존재한다.
    # 검증되지 않은 12월 31일을 충돌 값에 추가한다.
    intermediate = {
        "fields": {field: [] for field in FIELDS}
    }

    intermediate["fields"]["final_deadlines"] = [{
        "item_status": "present",
        "paragraph_index": 2,
        "normalized_value": {
            "date_type": "conflict",
            "start_iso": None,
            "end_iso": None,
            "conflict_values": [
                "2027-05-10T17:00:00+09:00",
                "2027-12-31T23:59:00+09:00",
            ],
        },
        "review_reasons": [],
        "review_note": None,
    }]

    try:
        _resolve_conflicting_dates(intermediate, document_input)
    except OutputValidationError:
        print("PASS: 후보에 없는 충돌 날짜 거부")
        return

    raise AssertionError(
        "날짜 후보에 없는 충돌 날짜가 허용되었습니다."
    )

def test_separate_rounds_explicit_conflict_rejected():
    """서로 다른 모집 차수의 날짜를 명시적 충돌로 묶으면 거부한다."""
    from ai.extraction_normalizer import _resolve_conflicting_dates
    from ai.extraction_errors import OutputValidationError

    examples = json.loads(
        (ROOT / "evaluation/examples/extraction_prompt_examples.json")
        .read_text(encoding="utf-8")
    )["examples"]

    example = next(
        e for e in examples
        if e["example_id"] == "conflicting_deadlines"
    )
    document_input = deepcopy(example["input"])

    # 서로 다른 모집 차수로 문서 변경
    document_input["paragraphs"][1]["text"] = "1차 모집"
    document_input["paragraphs"][2]["text"] = (
        "신청자는 2027년 5월 10일 17:00까지 신청서를 제출해야 합니다."
    )
    document_input["paragraphs"][3]["text"] = "2차 모집"
    document_input["paragraphs"][4]["text"] = (
        "신청자는 2027년 5월 11일 18:00까지 신청서를 제출해야 합니다."
    )

    for candidate in document_input["date_candidates"]:
        index = candidate["source_location"]["paragraph_index"]
        candidate["source_text"] = document_input["paragraphs"][index]["text"]

    intermediate = {"fields": {field: [] for field in FIELDS}}

    intermediate["fields"]["final_deadlines"] = [{
        "item_status": "present",
        "paragraph_index": 2,
        "normalized_value": {
            "date_type": "conflict",
            "start_iso": None,
            "end_iso": None,
            "conflict_values": [
                "2027-05-10T17:00:00+09:00",
                "2027-05-11T18:00:00+09:00",
            ],
        },
        "review_reasons": [],
        "review_note": None,
    }]

    try:
        _resolve_conflicting_dates(intermediate, document_input)
    except OutputValidationError:
        print("PASS: 서로 다른 모집 차수의 명시적 충돌 거부")
        return

    raise AssertionError(
        "서로 다른 모집 차수의 날짜를 충돌로 허용했습니다."
    )

def test_invalid_source_location_rejected():
    """원문 문단의 source_location이 잘못되면 거부한다."""

    document_input = {
        "document_complete": True,
        "paragraphs": [
            {
                "text": "신청자는 신청서를 제출해야 합니다.",
                "source_location": {
                    "paragraph_index": 999
                },
            }
        ],
        "date_candidates": [],
    }

    intermediate = {
        "fields": {field: [] for field in FIELDS}
    }

    try:
        normalize_extraction(intermediate, document_input)

    except (ExtractionInputError, OutputValidationError) as exc:
        print("발생한 오류:", type(exc).__name__)
        print("오류 사유:", getattr(exc, "reason", None))
        print("오류 메시지:", str(exc))

        if getattr(exc, "reason", None) == "INVALID_SOURCE_LOCATION":
            print("PASS: 잘못된 source_location 거부")
            return

        raise AssertionError(
            "source_location이 아닌 다른 이유로 거부되었습니다."
        ) from exc

    raise AssertionError(
        "잘못된 source_location이 허용되었습니다."
    )

def test_source_value_not_in_source_rejected():
    """원문에 없는 source_value를 그대로 출력하면 안 된다."""

    document_input = {
        "document_complete": True,
        "paragraphs": [
            {
                "text": "신청자는 신청서를 제출해야 합니다.",
                "source_location": {"paragraph_index": 0},
            }
        ],
        "date_candidates": [],
    }

    intermediate = {
    "fields": {field: [] for field in FIELDS}
}

    intermediate["fields"]["required_actions"] = [{
        "item_status": "present",
        "paragraph_index": 0,
        "source_value": "신청자는 여권을 제출해야 합니다.",
        "evidence_quote": "신청자는 신청서를 제출해야 합니다.",
        "normalized_value": {
            "action": "신청서 제출",
            "timing_relation": "unknown",
            "due_date": None,
        },
        "review_reasons": [],
        "review_note": None,
    }]
    try:
        result = normalize_extraction(intermediate, document_input)
    except (ExtractionInputError, OutputValidationError) as exc:
        print("발생한 오류:", type(exc).__name__)
        print("오류 사유:", getattr(exc, "reason", None))
        print("오류 메시지:", str(exc))
        raise

    actual = result["fields"]["required_actions"][0]["source_value"]

    assert actual != "신청자는 여권을 제출해야 합니다.", (
        "원문에 없는 source_value가 그대로 출력되었습니다."
    )

    print("PASS: 원문에 없는 source_value 보정")
    action = result["fields"]["required_actions"][0]
    assert action["review_required"] is True
    assert "normalization_uncertain" in action["review_reasons"]
    assert action["review_note"]

def test_source_location_checked_for_every_paragraph():
    """마지막 문단이 아니라 모든 문단의 source_location을 검사한다."""
    document_input = {
        "document_complete": True,
        "paragraphs": [
            {"text": "첫 문단입니다.", "source_location": {"paragraph_index": 5}},
            {"text": "둘째 문단입니다.", "source_location": {"paragraph_index": 1}},
        ],
        "date_candidates": [],
    }
    intermediate = {"fields": {field: [] for field in FIELDS}}

    try:
        normalize_extraction(intermediate, document_input)
    except ExtractionInputError as exc:
        assert exc.reason == "INVALID_SOURCE_LOCATION"
        print("PASS: 첫 문단의 잘못된 source_location 거부")
    else:
        raise AssertionError("첫 문단의 잘못된 source_location이 허용되었습니다.")


def test_rejects_document_quote_with_character_substitution():
    """서류 인용에서 한 글자 치환도 허용하지 않는다."""
    from ai.gemini_extractor import repair_document_quotes

    paragraph = "신분증을 반드시 제출해야 합니다."
    document_input = {
        "document_complete": True,
        "paragraphs": [
            {"text": paragraph, "source_location": {"paragraph_index": 0}},
        ],
        "date_candidates": [],
    }
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["required_documents"] = [{
        "item_status": "present",
        "paragraph_index": 0,
        "evidence_quote": "신분증을 반드시 제출헤야 합니다.",  # 한 글자 오탈자
        "source_value": "신분증",
        "normalized_value": {"name": "신분증", "requiredness": "required"},
        "review_reasons": [],
        "review_note": None,
    }]

    repair_document_quotes(intermediate, document_input)
    item = intermediate["fields"]["required_documents"][0]
    assert item["evidence_quote"] == "신분증을 반드시 제출헤야 합니다."
    try:
        normalize_extraction(intermediate, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "QUOTE_NOT_IN_SOURCE"
    else:
        raise AssertionError("원문과 다른 문자가 있는 인용이 허용되었습니다.")


def test_date_candidate_from_other_paragraph_rejected():
    """같은 날짜라도 다른 문단의 후보로는 검증을 통과할 수 없다. (리뷰 #3)"""
    from ai.extraction_validator import validate_date_candidates

    paragraphs = [
        {"text": "제출 마감은 2027년 5월 10일입니다.",
         "source_location": {"paragraph_index": 0}},
        {"text": "활동 시작일은 2027년 5월 10일입니다.",
         "source_location": {"paragraph_index": 1}},
    ]
    date_value = {
        "date_type": "exact_date",
        "start_iso": "2027-05-10",
        "end_iso": "2027-05-10",
        "timezone": None,
        "precision": "date",
        "conflict_values": [],
        "relative_to_event": None,
        "offset_value": None,
        "offset_unit": None,
        "boundary": None,
    }

    def candidate(index):
        return {
            "source_text": "2027년 5월 10일",
            "source_location": {"paragraph_index": index},
            "normalized_value": deepcopy(date_value),
        }

    result = {"fields": {field: [] for field in FIELDS}}
    result["fields"]["final_deadlines"] = [{
        "item_id": "DL-001",
        "item_status": "present",
        "evidence_quote": paragraphs[0]["text"],
        "source_location": {"paragraph_index": 0},
        "normalized_value": deepcopy(date_value),
    }]

    # 1. 활동 시작일 문단의 후보만 있으면 거부
    document_input = {
        "document_complete": True,
        "paragraphs": paragraphs,
        "date_candidates": [candidate(1)],
    }
    try:
        validate_date_candidates(result, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "DATE_CANDIDATE_MISMATCH"
        print("PASS: 다른 문단의 같은 날짜 후보 거부")
    else:
        raise AssertionError("다른 문단의 날짜 후보로 검증을 통과했습니다.")

    # 2. 같은 날짜가 두 문단에 있으면 마감 문단의 후보로 통과
    document_input["date_candidates"] = [candidate(0), candidate(1)]
    validate_date_candidates(result, document_input)
    print("PASS: 같은 날짜가 여러 문단에 있을 때 위치로 구분")

def test_due_date_dependency_mismatch():
    """연결된 마감일과 실행사항의 날짜가 다르면 거부한다."""
    from ai.extraction_validator import validate_cross_field_consistency

    result = {
        "fields": {
            field: [] for field in FIELDS
        }
    }

    result["fields"]["final_deadlines"] = [{
        "item_id": "DL-001",
        "item_status": "present",
        "normalized_value": {
            "date_type": "exact_date",
            "start_iso": "2027-03-20",
            "end_iso": "2027-03-20",
            "timezone": None,
            "precision": "date",
        },
    }]

    result["fields"]["required_actions"] = [{
        "item_id": "ACT-001",
        "item_status": "present",
        "normalized_value": {
            "due_date": {
                "date_type": "exact_date",
                "start_iso": "2027-03-10",
                "end_iso": "2027-03-10",
                "timezone": None,
                "precision": "date",
            },
            "dependency_item_ids": ["DL-001"],
        },
    }]

    try:
        validate_cross_field_consistency(result)
    except OutputValidationError as exc:
        assert exc.reason == "CROSS_FIELD_INCONSISTENT"
        print("PASS: 연결된 마감일과 due_date 불일치 거부")
    else:
        raise AssertionError(
            "연결된 마감일과 due_date가 다른데도 통과했습니다."
        )
def test_due_date_dependency_match():
    """연결된 마감일과 실행사항의 날짜가 같으면 통과한다."""
    from ai.extraction_validator import validate_cross_field_consistency

    date_value = {
        "date_type": "exact_date",
        "start_iso": "2027-03-10",
        "end_iso": "2027-03-10",
        "timezone": None,
        "precision": "date",
    }

    result = {
        "fields": {field: [] for field in FIELDS}
    }

    result["fields"]["final_deadlines"] = [{
        "item_id": "DL-001",
        "item_status": "present",
        "normalized_value": date_value.copy(),
    }]

    result["fields"]["required_actions"] = [{
        "item_id": "ACT-001",
        "item_status": "present",
        "normalized_value": {
            "due_date": date_value.copy(),
            "dependency_item_ids": ["DL-001"],
        },
    }]

    validate_cross_field_consistency(result)
    print("PASS: 연결된 마감일과 due_date 일치 허용")

def test_relative_due_date_dependency_mismatch():
    """연결된 상대기한의 offset_value가 다르면 거부한다."""
    from ai.extraction_validator import validate_cross_field_consistency

    relative_date = {
        "date_type": "relative_deadline",
        "start_iso": None,
        "end_iso": None,
        "timezone": None,
        "precision": None,
        "relative_to_event": "선정 결과 발표",
        "offset_value": 7,
        "offset_unit": "day",
        "boundary": "within",
    }

    result = {
        "fields": {field: [] for field in FIELDS}
    }

    result["fields"]["final_deadlines"] = [{
        "item_id": "DL-001",
        "item_status": "present",
        "normalized_value": relative_date.copy(),
    }]

    action_due_date = relative_date.copy()
    action_due_date["offset_value"] = 14

    result["fields"]["required_actions"] = [{
        "item_id": "ACT-001",
        "item_status": "present",
        "normalized_value": {
            "due_date": action_due_date,
            "dependency_item_ids": ["DL-001"],
        },
    }]

    try:
        validate_cross_field_consistency(result)
    except OutputValidationError as exc:
        assert exc.reason == "CROSS_FIELD_INCONSISTENT"
        print("PASS: 상대기한 offset_value 불일치 거부")
    else:
        raise AssertionError(
            "상대기한 offset_value가 다른데도 통과했습니다."
        )
CONFLICT_A = "본문: 신청서는 2027년 5월 10일 17:00까지 제출해야 합니다."
CONFLICT_B = "일정 안내: 신청서는 2027년 5월 11일 18:00까지 제출해야 합니다."
ACTIVITY_C = "활동은 2027년 5월 11일 18:00에 시작합니다."
ISO_1 = "2027-05-10T17:00:00+09:00"
ISO_2 = "2027-05-11T18:00:00+09:00"


def _doc(texts, candidates):
    return {
        "document_complete": True,
        "paragraphs": [
            {"text": text, "source_location": {"paragraph_index": i}}
            for i, text in enumerate(texts)
        ],
        "date_candidates": candidates,
    }


def _candidate(index, source_text, iso):
    return {
        "source_text": source_text,
        "source_location": {"paragraph_index": index},
        "normalized_value": {
            "date_type": "exact_datetime",
            "start_iso": iso,
            "end_iso": iso,
            "timezone": "Asia/Seoul",
            "precision": "minute",
        },
    }


def _conflict_result(index, quote, values):
    result = {"fields": {field: [] for field in FIELDS}}
    result["fields"]["final_deadlines"] = [{
        "item_id": "DL-001",
        "item_status": "present",
        "evidence_quote": quote,
        "source_value": quote,
        "source_location": {"paragraph_index": index},
        "normalized_value": {
            "date_type": "conflict",
            "start_iso": None,
            "end_iso": None,
            "precision": "minute",
            "conflict_values": values,
        },
    }]
    return result


def _expect_date_mismatch(result, document_input, message):
    from ai.extraction_validator import validate_date_candidates

    try:
        validate_date_candidates(result, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "DATE_CANDIDATE_MISMATCH"
        print(f"PASS: {message}")
    else:
        raise AssertionError(f"통과하면 안 됩니다: {message}")


def test_validator_conflict_rules():
    """리뷰 #4: validator가 충돌 날짜의 근거·모집 차수·제출 의무를 확인한다."""
    from ai.extraction_validator import validate_date_candidates

    both = [
        _candidate(0, "2027년 5월 10일 17:00", ISO_1),
        _candidate(1, "2027년 5월 11일 18:00", ISO_2),
    ]

    # 1. 같은 제출 의무의 충돌은 통과 (본문/일정 안내 머리말은 무시)
    validate_date_candidates(
        _conflict_result(0, CONFLICT_A, [ISO_1, ISO_2]),
        _doc([CONFLICT_A, CONFLICT_B], both),
    )
    print("PASS: 같은 제출 의무의 충돌 허용")

    # 2. 후보가 비어 있으면 원문에 없는 충돌 날짜 거부
    _expect_date_mismatch(
        _conflict_result(0, CONFLICT_A, [ISO_1, ISO_2]),
        _doc([CONFLICT_A, CONFLICT_B], []),
        "후보가 없을 때 충돌 날짜 거부",
    )

    # 3. 마감일과 활동 시작일을 하나의 충돌로 묶으면 거부
    _expect_date_mismatch(
        _conflict_result(0, CONFLICT_A, [ISO_1, ISO_2]),
        _doc([CONFLICT_A, ACTIVITY_C], both),
        "서로 다른 일정의 날짜를 충돌로 묶으면 거부",
    )

    # 4. 서로 다른 모집 차수의 날짜를 충돌로 묶으면 거부
    _expect_date_mismatch(
        _conflict_result(1, CONFLICT_A, [ISO_1, ISO_2]),
        _doc(
            ["1차 모집", CONFLICT_A, "2차 모집", CONFLICT_B],
            [
                _candidate(1, "2027년 5월 10일 17:00", ISO_1),
                _candidate(3, "2027년 5월 11일 18:00", ISO_2),
            ],
        ),
        "validator: 서로 다른 모집 차수의 충돌 거부",
    )


def test_normalizer_explicit_conflict_other_obligation_rejected():
    """normalizer도 같은 기준으로 다른 제출 의무의 명시적 충돌을 거부한다."""
    from ai.extraction_normalizer import _resolve_conflicting_dates

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [{
        "item_status": "present",
        "paragraph_index": 0,
        "normalized_value": {
            "date_type": "conflict",
            "start_iso": None,
            "end_iso": None,
            "conflict_values": [ISO_1, ISO_2],
        },
    }]

    try:
        _resolve_conflicting_dates(
            intermediate,
            _doc(
                [CONFLICT_A, ACTIVITY_C],
                [
                    _candidate(0, "2027년 5월 10일 17:00", ISO_1),
                    _candidate(1, "2027년 5월 11일 18:00", ISO_2),
                ],
            ),
        )
    except OutputValidationError as exc:
        assert exc.reason == "UNVERIFIED_DATE_CONFLICT"
        print("PASS: normalizer: 다른 제출 의무의 명시적 충돌 거부")
    else:
        raise AssertionError("다른 제출 의무의 날짜를 충돌로 허용했습니다.")

    SAME_SENTENCE_1 = "신청자는 2027년 5월 10일 17:00까지 신청서를 제출해야 합니다."
SAME_SENTENCE_2 = "신청자는 2027년 5월 11일 18:00까지 신청서를 제출해야 합니다."


def _deadline_intermediate(pairs):
    intermediate = {"fields": {field: [] for field in FIELDS}}
    for index, text, iso in pairs:
        intermediate["fields"]["final_deadlines"].append({
            "item_status": "present",
            "paragraph_index": index,
            "evidence_quote": text,
            "source_value": text,
            "normalized_value": {
                "date_type": "exact_datetime",
                "start_iso": iso,
                "end_iso": iso,
                "timezone": "Asia/Seoul",
                "precision": "minute",
            },
            "review_reasons": [],
            "review_note": None,
        })
    return intermediate


def _date_types(result):
    return [
        item["normalized_value"]["date_type"]
        for item in result["fields"]["final_deadlines"]
    ]


def test_different_sections_not_conflict():
    """리뷰 #1: 문장이 같아도 섹션이 다르면 충돌로 묶지 않는다."""
    candidates = [
        _candidate(0, "2027년 5월 10일 17:00", ISO_1),
        _candidate(1, "2027년 5월 11일 18:00", ISO_2),
    ]
    document_input = _doc([SAME_SENTENCE_1, SAME_SENTENCE_2], candidates)
    document_input["paragraphs"][0]["source_location"]["section"] = "일반전형"
    document_input["paragraphs"][1]["source_location"]["section"] = "특별전형"

    result = normalize_extraction(
        _deadline_intermediate([
            (0, SAME_SENTENCE_1, ISO_1),
            (1, SAME_SENTENCE_2, ISO_2),
        ]),
        document_input,
    )
    assert "conflict" not in _date_types(result)
    print("PASS: 섹션이 다른 마감일은 충돌로 묶지 않음")

    _expect_date_mismatch(
        _conflict_result(0, SAME_SENTENCE_1, [ISO_1, ISO_2]),
        document_input,
        "validator: 섹션이 다른 날짜의 명시적 충돌 거부",
    )

    # 섹션이 같으면 기존처럼 충돌로 묶는다.
    for paragraph in document_input["paragraphs"]:
        paragraph["source_location"]["section"] = "접수 안내"

    result = normalize_extraction(
        _deadline_intermediate([
            (0, SAME_SENTENCE_1, ISO_1),
            (1, SAME_SENTENCE_2, ISO_2),
        ]),
        document_input,
    )
    assert _date_types(result) == ["conflict", "conflict"]
    print("PASS: 같은 섹션의 상충 마감일은 충돌로 묶음")


def test_inline_recruitment_round_not_conflict():
    """'1차 모집: ...'처럼 문장 앞에 붙은 모집 차수도 구분한다."""
    first = "1차 모집: " + SAME_SENTENCE_1
    second = "2차 모집: " + SAME_SENTENCE_2
    document_input = _doc(
        [first, second],
        [
            _candidate(0, "2027년 5월 10일 17:00", ISO_1),
            _candidate(1, "2027년 5월 11일 18:00", ISO_2),
        ],
    )

    result = normalize_extraction(
        _deadline_intermediate([(0, first, ISO_1), (1, second, ISO_2)]),
        document_input,
    )
    assert "conflict" not in _date_types(result)
    print("PASS: 문장 앞 모집 차수가 다른 마감일 분리")

    _expect_date_mismatch(
        _conflict_result(0, first, [ISO_1, ISO_2]),
        document_input,
        "validator: 문장 앞 모집 차수가 다른 충돌 거부",
    )


def test_recruitment_round_from_section_name():
    """섹션 이름에 포함된 모집 차수를 인식한다."""
    from ai.schedule_context import recruitment_round

    document_input = _doc([SAME_SENTENCE_1, SAME_SENTENCE_2], [])
    document_input["paragraphs"][0]["source_location"]["section"] = "1차 모집 안내"
    document_input["paragraphs"][1]["source_location"]["section"] = "2차 모집 안내"

    paragraphs = document_input["paragraphs"]
    assert recruitment_round(paragraphs, 0) == "1"
    assert recruitment_round(paragraphs, 1) == "2"
    print("PASS: 섹션 이름의 모집 차수 인식")
SAME_SENTENCE_1 = "신청자는 2027년 5월 10일 17:00까지 신청서를 제출해야 합니다."
SAME_SENTENCE_2 = "신청자는 2027년 5월 11일 18:00까지 신청서를 제출해야 합니다."


def _deadline_intermediate(pairs):
    intermediate = {"fields": {field: [] for field in FIELDS}}
    for index, text, iso in pairs:
        intermediate["fields"]["final_deadlines"].append({
            "item_status": "present",
            "paragraph_index": index,
            "evidence_quote": text,
            "source_value": text,
            "normalized_value": {
                "date_type": "exact_datetime",
                "start_iso": iso,
                "end_iso": iso,
                "timezone": "Asia/Seoul",
                "precision": "minute",
            },
            "review_reasons": [],
            "review_note": None,
        })
    return intermediate


def _date_types(result):
    return [
        item["normalized_value"]["date_type"]
        for item in result["fields"]["final_deadlines"]
    ]


def test_different_sections_not_conflict():
    """리뷰 #1: 문장이 같아도 섹션이 다르면 충돌로 묶지 않는다."""
    candidates = [
        _candidate(0, "2027년 5월 10일 17:00", ISO_1),
        _candidate(1, "2027년 5월 11일 18:00", ISO_2),
    ]
    document_input = _doc([SAME_SENTENCE_1, SAME_SENTENCE_2], candidates)
    document_input["paragraphs"][0]["source_location"]["section"] = "일반전형"
    document_input["paragraphs"][1]["source_location"]["section"] = "특별전형"

    result = normalize_extraction(
        _deadline_intermediate([
            (0, SAME_SENTENCE_1, ISO_1),
            (1, SAME_SENTENCE_2, ISO_2),
        ]),
        document_input,
    )
    assert "conflict" not in _date_types(result)
    print("PASS: 섹션이 다른 마감일은 충돌로 묶지 않음")

    _expect_date_mismatch(
        _conflict_result(0, SAME_SENTENCE_1, [ISO_1, ISO_2]),
        document_input,
        "validator: 섹션이 다른 날짜의 명시적 충돌 거부",
    )

    # 섹션이 같으면 기존처럼 충돌로 묶는다.
    for paragraph in document_input["paragraphs"]:
        paragraph["source_location"]["section"] = "접수 안내"

    result = normalize_extraction(
        _deadline_intermediate([
            (0, SAME_SENTENCE_1, ISO_1),
            (1, SAME_SENTENCE_2, ISO_2),
        ]),
        document_input,
    )
    assert _date_types(result) == ["conflict", "conflict"]
    print("PASS: 같은 섹션의 상충 마감일은 충돌로 묶음")


def test_inline_recruitment_round_not_conflict():
    """'1차 모집: ...'처럼 문장 앞에 붙은 모집 차수도 구분한다."""
    first = "1차 모집: " + SAME_SENTENCE_1
    second = "2차 모집: " + SAME_SENTENCE_2
    document_input = _doc(
        [first, second],
        [
            _candidate(0, "2027년 5월 10일 17:00", ISO_1),
            _candidate(1, "2027년 5월 11일 18:00", ISO_2),
        ],
    )

    result = normalize_extraction(
        _deadline_intermediate([(0, first, ISO_1), (1, second, ISO_2)]),
        document_input,
    )
    assert "conflict" not in _date_types(result)
    print("PASS: 문장 앞 모집 차수가 다른 마감일 분리")

    _expect_date_mismatch(
        _conflict_result(0, first, [ISO_1, ISO_2]),
        document_input,
        "validator: 문장 앞 모집 차수가 다른 충돌 거부",
    )


def test_recruitment_round_from_section_name():
    """섹션 이름에 포함된 모집 차수를 인식한다."""
    from ai.schedule_context import recruitment_round

    document_input = _doc([SAME_SENTENCE_1, SAME_SENTENCE_2], [])
    document_input["paragraphs"][0]["source_location"]["section"] = "1차 모집 안내"
    document_input["paragraphs"][1]["source_location"]["section"] = "2차 모집 안내"

    paragraphs = document_input["paragraphs"]
    assert recruitment_round(paragraphs, 0) == "1"
    assert recruitment_round(paragraphs, 1) == "2"
    print("PASS: 섹션 이름의 모집 차수 인식")
def _time_unspecified_case(review_reasons, review_note):
    """날짜만 있는 마감 문서와 time_unspecified 중간 JSON을 만든다."""
    from ai.gemini_extractor import load_example

    document_input = deepcopy(load_example("conflicting_deadlines")["input"])
    text = "신청자는 2027년 5월 10일까지 신청서를 제출해야 합니다."
    document_input["paragraphs"][2]["text"] = text
    document_input["date_candidates"] = [{
        "source_text": "2027년 5월 10일",
        "source_location": {"paragraph_index": 2},
        "normalized_value": {
            "date_type": "exact_date",
            "start_iso": "2027-05-10",
            "end_iso": "2027-05-10",
            "timezone": None,
            "precision": "date",
            "conflict_values": [],
            "relative_to_event": None,
            "offset_value": None,
            "offset_unit": None,
            "boundary": None,
            "notes": None,
        },
    }]

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [{
        "item_status": "present",
        "paragraph_index": 2,
        "evidence_quote": text,
        "source_value": text,
        "normalized_value": {
            "date_type": "time_unspecified",
            "start_iso": "2027-05-10",
            "end_iso": "2027-05-10",
            "precision": "date",
        },
        "review_reasons": review_reasons,
        "review_note": review_note,
    }]
    return intermediate, document_input


def test_time_unspecified_deadline_contract():
    """리뷰 #10: 날짜만 있는 마감은 time_unspecified + date_incomplete로 표현한다."""
    from ai.gemini_extractor import load_output_schema
    from ai.extraction_validator import validate_grounding

    validator = Draft202012Validator(
        load_output_schema(), format_checker=FormatChecker()
    )

    # 1. 프롬프트 규칙대로 작성하면 normalizer·스키마·근거 검증을 모두 통과
    intermediate, document_input = _time_unspecified_case(
        ["date_incomplete"],
        "마감 시각이 명시되지 않아 확인이 필요합니다.",
    )
    result = normalize_extraction(intermediate, document_input)
    deadline = result["fields"]["final_deadlines"][0]

    assert deadline["normalized_value"]["date_type"] == "time_unspecified"
    assert deadline["review_required"] is True
    assert not list(validator.iter_errors(result))
    validate_grounding(result, document_input)
    print("PASS: exact_date 후보를 time_unspecified 마감으로 표현")

    # 2. 검토 사유를 비우면 스키마 검증에서 실패해야 한다
    intermediate, document_input = _time_unspecified_case([], None)
    result = normalize_extraction(intermediate, document_input)

    assert list(validator.iter_errors(result)), (
        "검토 사유 없는 time_unspecified가 스키마를 통과했습니다."
    )
    print("PASS: 검토 사유 없는 time_unspecified 거부")\

ALTERNATIVE_TEXT = "신청자는 신분증 또는 여권 중 하나를 제출해야 합니다."


def _document_case(text, documents):
    """서류 항목들을 담은 중간 JSON과 완전한 형식의 문서 입력을 만든다."""
    from ai.gemini_extractor import load_example

    document_input = deepcopy(load_example("conflicting_deadlines")["input"])
    document_input["paragraphs"][2]["text"] = text
    document_input["date_candidates"] = []

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["required_documents"] = [
        {
            "item_status": "present",
            "paragraph_index": 2,
            "evidence_quote": text,
            "source_value": text,
            "normalized_value": normalized,
            "review_reasons": [],
            "review_note": None,
        }
        for normalized in documents
    ]
    return intermediate, document_input


def _alternative_document(name, bundle):
    return {
        "name": name,
        "requiredness": "conditional",
        "condition": "신분증 또는 여권 중 하나 제출",
        "alternative_group_id": "ALT-1",
        "alternative_set_operator": "any_of",
        "alternative_bundle_id": f"ALT-1-B{bundle}",
        "bundle_operator": "all_of",
        "alternative_clause_id": f"ALT-1-B{bundle}-C1",
        "clause_operator": "all_of",
    }


def test_alternative_documents_without_group_rejected():
    """리뷰 #9: '신분증 또는 여권 중 하나'를 그룹 없이 둘 다 required로 추출하면 실패한다."""
    from ai.extraction_validator import validate_document_alternatives

    intermediate, document_input = _document_case(
        ALTERNATIVE_TEXT,
        [
            {"name": "신분증", "requiredness": "required"},
            {"name": "여권", "requiredness": "required"},
        ],
    )
    result = normalize_extraction(intermediate, document_input)

    try:
        validate_document_alternatives(result, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "DOCUMENT_ALTERNATIVE_MISMATCH"
        print("PASS: 그룹 없는 대체 서류의 required 추출 거부")
    else:
        raise AssertionError("대체 관계 서류를 둘 다 required로 허용했습니다.")

    try:
        validate_grounding(result, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "GROUNDING_FAILED"
        print("PASS: validate_grounding에서도 대체 서류 오류 보고")
    else:
        raise AssertionError("validate_grounding이 대체 서류 오류를 놓쳤습니다.")


def test_alternative_documents_with_group_pass():
    """프롬프트 예시 1대로 세트·번들·절을 작성하면 모든 검증을 통과한다."""
    from ai.gemini_extractor import load_output_schema

    intermediate, document_input = _document_case(
        ALTERNATIVE_TEXT,
        [_alternative_document("신분증", 1), _alternative_document("여권", 2)],
    )
    result = normalize_extraction(intermediate, document_input)

    validator = Draft202012Validator(
        load_output_schema(), format_checker=FormatChecker()
    )
    assert not list(validator.iter_errors(result))
    assert not lint_answer(result)
    validate_grounding(result, document_input)
    print("PASS: 세트·번들·절로 묶은 대체 서류 허용")

    # 그룹은 만들었지만 any_of 세트의 서류를 required로 두면 lint가 거부한다.
    wrong = [_alternative_document("신분증", 1), _alternative_document("여권", 2)]
    for document in wrong:
        document["requiredness"] = "required"

    intermediate, document_input = _document_case(ALTERNATIVE_TEXT, wrong)
    result = normalize_extraction(intermediate, document_input)
    assert any("required" in error for error in lint_answer(result))
    print("PASS: any_of 세트 안의 required 서류는 lint가 거부")


def test_all_of_documents_not_flagged():
    """'A와 B 모두 제출'은 대체 관계가 아니므로 둘 다 required여도 통과한다."""
    intermediate, document_input = _document_case(
        "신청자는 신분증과 여권을 모두 제출해야 합니다.",
        [
            {"name": "신분증", "requiredness": "required"},
            {"name": "여권", "requiredness": "required"},
        ],
    )
    result = normalize_extraction(intermediate, document_input)
    validate_grounding(result, document_input)
    print("PASS: 모두 제출하는 서류는 대체 관계로 보지 않음")
def test_due_date_without_dependency_rejected():
    """리뷰 #5: dependency_item_ids=[]인데 due_date가 있으면 실패한다."""
    from ai.extraction_validator import validate_cross_field_consistency

    date_value = {
        "date_type": "exact_date",
        "start_iso": "2027-03-10",
        "end_iso": "2027-03-10",
        "timezone": None,
        "precision": "date",
    }

    result = {"fields": {field: [] for field in FIELDS}}
    result["fields"]["final_deadlines"] = [{
        "item_id": "DL-001",
        "item_status": "present",
        "normalized_value": dict(date_value),
    }]
    result["fields"]["required_actions"] = [{
        "item_id": "ACT-001",
        "item_status": "present",
        "normalized_value": {
            "due_date": dict(date_value),   # 날짜는 같지만
            "dependency_item_ids": [],       # 연결 근거가 없음
        },
    }]

    try:
        validate_cross_field_consistency(result)
    except OutputValidationError as exc:
        assert exc.reason == "CROSS_FIELD_INCONSISTENT"
        print("PASS: 연결 없는 due_date 거부")
    else:
        raise AssertionError("dependency_item_ids=[]인 due_date가 통과했습니다.")


def test_due_date_from_other_paragraph_rejected():
    """리뷰 #5: 다른 문단의 마감일을 실행사항의 due_date로 가져오면 실패한다."""
    deadline_text = "신청자는 2027년 5월 10일 17:00까지 신청서를 제출해야 합니다."
    action_text = "선정자는 참여 의사를 확인해야 합니다."

    document_input = _doc(
        [deadline_text, action_text],
        [_candidate(0, "2027년 5월 10일 17:00", ISO_1)],
    )

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["required_actions"] = [{
        "item_status": "present",
        "paragraph_index": 1,
        "evidence_quote": action_text,
        "source_value": action_text,
        "normalized_value": {
            "action": "참여 의사 확인",
            "timing_relation": "unknown",
            # 0번 문단의 마감일을 1번 문단의 행동에 붙인 경우
            "due_date": {
                "date_type": "exact_datetime",
                "start_iso": ISO_1,
                "end_iso": ISO_1,
                "timezone": "Asia/Seoul",
                "precision": "minute",
            },
        },
        "review_reasons": [],
        "review_note": None,
    }]

    try:
        normalize_extraction(intermediate, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "UNVERIFIED_DATE_CANDIDATE"
        print("PASS: 다른 문단의 마감일을 due_date로 사용하면 거부")
    else:
        raise AssertionError("다른 문단의 마감일이 due_date로 허용되었습니다.")

def test_conflict_without_values_recovered_from_candidates():
    """실제 응답 재현: conflict_values를 생략한 충돌을 같은 의무의 후보로 복구한다."""
    from ai.extraction_validator import validate_date_candidates

    document_input = _doc(
        [CONFLICT_A, CONFLICT_B],
        [
            _candidate(0, "2027년 5월 10일 17:00", ISO_1),
            _candidate(1, "2027년 5월 11일 18:00", ISO_2),
        ],
    )

    def conflict_item(index, quote):
        return {
            "item_status": "present",
            "paragraph_index": index,
            "evidence_quote": quote,
            "source_value": quote,
            "normalized_value": {          # conflict_values 없음
                "date_type": "conflict",
                "start_iso": None,
                "end_iso": None,
                "precision": "minute",
            },
            "review_reasons": ["conflicting_source"],
            "review_note": "다른 문단의 마감일과 상충합니다.",
        }

    quote_a = CONFLICT_A.split(": ", 1)[1]
    quote_b = CONFLICT_B.split(": ", 1)[1]

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [
        conflict_item(0, quote_a),
        conflict_item(1, quote_b),
    ]

    result = normalize_extraction(intermediate, document_input)
    for deadline in result["fields"]["final_deadlines"]:
        assert deadline["normalized_value"]["conflict_values"] == [ISO_1, ISO_2]
    validate_date_candidates(result, document_input)
    print("PASS: conflict_values를 생략한 충돌을 후보로 복구")

    # 짝이 없는 충돌은 복구하지 않고 거부한다.
    single = {"fields": {field: [] for field in FIELDS}}
    single["fields"]["final_deadlines"] = [conflict_item(0, quote_a)]

    try:
        normalize_extraction(single, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "UNVERIFIED_DATE_CONFLICT"
        print("PASS: 짝이 없는 충돌은 복구하지 않음")
    else:
        raise AssertionError("상대 날짜가 없는 충돌을 허용했습니다.")
def test_model_dependency_ids_replaced_by_python():
    """리뷰 #11: 모델이 넣은 잘못된 dependency_item_ids는 버리고 Python이 다시 연결한다."""
    from ai.extraction_validator import validate_cross_field_consistency

    text_0 = "신청자는 2027년 5월 10일 17:00까지 신청서를 제출해야 합니다."
    text_1 = "선정 결과 확인은 2027년 5월 11일 18:00까지 해야 합니다."
    document_input = _doc(
        [text_0, text_1],
        [
            _candidate(0, "2027년 5월 10일 17:00", ISO_1),
            _candidate(1, "2027년 5월 11일 18:00", ISO_2),
        ],
    )

    def deadline(index, text, iso):
        return {
            "item_status": "present",
            "paragraph_index": index,
            "evidence_quote": text,
            "source_value": text,
            "normalized_value": {
                "date_type": "exact_datetime",
                "start_iso": iso,
                "end_iso": iso,
                "timezone": "Asia/Seoul",
                "precision": "minute",
            },
            "review_reasons": [],
            "review_note": None,
        }

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [
        deadline(0, text_0, ISO_1),
        deadline(1, text_1, ISO_2),
    ]
    intermediate["fields"]["required_actions"] = [{
        "item_status": "present",
        "paragraph_index": 0,
        "evidence_quote": text_0,
        "source_value": text_0,
        "normalized_value": {
            "action": "신청서 제출",
            "timing_relation": "unknown",
            # 관련 없는 DL-002와 존재하지 않는 DL-999를 모델이 넣은 경우
            "dependency_item_ids": ["DL-002", "DL-999"],
        },
        "review_reasons": [],
        "review_note": None,
    }]

    result = normalize_extraction(intermediate, document_input)
    dependencies = (
        result["fields"]["required_actions"][0]["normalized_value"]["dependency_item_ids"]
    )

    assert [d for d in dependencies if d.startswith("DL-")] == ["DL-001"], dependencies
    assert "DL-002" not in dependencies and "DL-999" not in dependencies, dependencies
    validate_cross_field_consistency(result)
    print("PASS: 모델의 잘못된 dependency ID를 버리고 원문 근거로 다시 연결")
def test_round_heading_with_suffix_not_conflict():
    """리뷰 #1 후속: '1차 모집 안내'처럼 제목에 말이 붙어도 차수를 구분한다."""
    from ai.extraction_validator import validate_date_candidates

    document_input = _doc(
        ["1차 모집 안내", SAME_SENTENCE_1, "2차 모집 안내", SAME_SENTENCE_2],
        [
            _candidate(1, "2027년 5월 10일 17:00", ISO_1),
            _candidate(3, "2027년 5월 11일 18:00", ISO_2),
        ],
    )

    result = normalize_extraction(
        _deadline_intermediate([
            (1, SAME_SENTENCE_1, ISO_1),
            (3, SAME_SENTENCE_2, ISO_2),
        ]),
        document_input,
    )
    assert "conflict" not in _date_types(result)
    print("PASS: '1차 모집 안내' 제목의 마감일은 충돌로 묶지 않음")

    _expect_date_mismatch(
        _conflict_result(1, SAME_SENTENCE_1, [ISO_1, ISO_2]),
        document_input,
        "validator: '모집 안내' 제목이 다른 날짜의 충돌 거부",
    )


def test_same_paragraph_different_obligations_not_conflict():
    """리뷰 #1 후속: 같은 문단의 서로 다른 제출 의무는 충돌이 아니다."""
    text = "신청서는 2027년 5월 10일 17:00까지, 추천서는 2027년 5월 11일 18:00까지 제출해야 합니다."
    document_input = _doc(
        [text],
        [
            _candidate(0, "2027년 5월 10일 17:00", ISO_1),
            _candidate(0, "2027년 5월 11일 18:00", ISO_2),
        ],
    )

    result = normalize_extraction(
        _deadline_intermediate([(0, text, ISO_1), (0, text, ISO_2)]),
        document_input,
    )
    assert "conflict" not in _date_types(result)
    print("PASS: 같은 문단의 서로 다른 제출 의무는 충돌로 묶지 않음")

    _expect_date_mismatch(
        _conflict_result(0, text, [ISO_1, ISO_2]),
        document_input,
        "validator: 같은 문단의 다른 의무를 하나의 충돌로 묶으면 거부",
    )


def test_multi_round_sentence_is_not_heading():
    """'1차 모집과 2차 모집은 ...' 같은 문장은 모집 차수 제목으로 보지 않는다."""
    from ai.schedule_context import recruitment_round

    document_input = _doc(["1차 모집과 2차 모집은 별도로 진행됩니다.", SAME_SENTENCE_1], [])
    assert recruitment_round(document_input["paragraphs"], 1) is None
    print("PASS: 차수가 여러 개인 문장은 제목으로 보지 않음")


def _required_document_case(text, names):
    document_input = {
        "document_complete": True,
        "paragraphs": [{"text": text, "source_location": {"paragraph_index": 0}}],
        "date_candidates": [],
    }
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["required_documents"] = [
        {
            "item_status": "present",
            "paragraph_index": 0,
            "evidence_quote": text,
            "source_value": text,
            "normalized_value": {"name": name, "requiredness": "required"},
            "review_reasons": [],
            "review_note": None,
        }
        for name in names
    ]
    return normalize_extraction(intermediate, document_input), document_input


def test_negated_obligation_not_required():
    """리뷰 #2 후속: 인용 복구와 관계없이 부정 표현이 있으면 required로 확정하지 않는다."""
    for text in (
        "신분증은 제출하지 않아도 됩니다.",
        "신분증은 제출해야 하는 서류가 아닙니다.",
    ):
        result, _ = _required_document_case(text, ["신분증"])
        document = result["fields"]["required_documents"][0]

        assert document["normalized_value"]["requiredness"] == "unknown", text
        assert document["review_required"] is True, text
        assert "normalization_uncertain" in document["review_reasons"], text

    print("PASS: 정확히 인용된 부정 표현도 required로 확정하지 않음")

    # 한 문장에 여러 서류가 있으면 서류별로 판단한다.
    result, _ = _required_document_case(
        "신분증은 제출해야 하고, 통장사본은 제출하지 않아도 됩니다.",
        ["신분증", "통장사본"],
    )
    identity, bankbook = result["fields"]["required_documents"]

    assert identity["normalized_value"]["requiredness"] == "required"
    assert identity["review_required"] is False
    assert bankbook["normalized_value"]["requiredness"] == "unknown"
    print("PASS: 같은 문장의 서류별 제출 의무를 구분")


def test_negated_obligation_gate_in_validator():
    """어떤 경로로든 부정 표현 서류가 required로 남으면 validator가 거부한다."""
    from ai.extraction_validator import validate_document_obligations

    result = {"fields": {field: [] for field in FIELDS}}
    result["fields"]["required_documents"] = [{
        "item_id": "DOC-001",
        "item_status": "present",
        "source_location": {"paragraph_index": 0},
        "normalized_value": {"name": "신분증", "requiredness": "required"},
    }]
    document_input = {
        "document_complete": True,
        "paragraphs": [{
            "text": "신분증은 제출해야 하는 서류가 아닙니다.",
            "source_location": {"paragraph_index": 0},
        }],
    }

    try:
        validate_document_obligations(result, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "DOCUMENT_OBLIGATION_MISMATCH"
        print("PASS: 부정 표현 서류의 required를 validator가 거부")
    else:
        raise AssertionError("부정 표현 서류가 required로 통과했습니다.")


def test_quote_repair_skips_negated_obligation():
    """'제출해야 하는 서류가 아닙니다'는 복구 경로에서 의무 근거로 보지 않는다."""
    from ai.gemini_extractor import repair_document_quotes

    paragraph = "신분증은 제출해야 하는 서류가 아닙니다."
    document_input = {
        "document_complete": True,
        "paragraphs": [{"text": paragraph, "source_location": {"paragraph_index": 0}}],
        "date_candidates": [],
    }
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["required_documents"] = [{
        "item_status": "present",
        "paragraph_index": 0,
        "evidence_quote": "신분증은 제출해야 하는 서류가 아닙다.",  # 한 글자 오탈자
        "source_value": "신분증",
        "normalized_value": {"name": "신분증", "requiredness": "required"},
        "review_reasons": [],
        "review_note": None,
    }]

    repair_document_quotes(intermediate, document_input)
    assert intermediate["fields"]["required_documents"][0]["evidence_quote"] != paragraph
    try:
        normalize_extraction(intermediate, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "QUOTE_NOT_IN_SOURCE"
    else:
        raise AssertionError("원문과 다른 부정 표현 인용이 허용되었습니다.")

    intermediate["fields"]["required_documents"][0]["evidence_quote"] = paragraph
    result = normalize_extraction(intermediate, document_input)
    document = result["fields"]["required_documents"][0]
    assert document["normalized_value"]["requiredness"] != "required"
    assert document["review_required"] is True
    print("PASS: 부정 표현 문장은 required 근거로 복구하지 않음")

def _application_method_case(extra):
    text = "신청자는 https://example.org/apply 에서 온라인으로 신청합니다."
    document_input = {
        "document_complete": True,
        "paragraphs": [{"text": text, "source_location": {"paragraph_index": 0}}],
        "date_candidates": [],
    }
    normalized = {
        "channel": "online",
        "endpoint": "https://example.org/apply",
        "actor": "신청자",
    }
    normalized.update(extra)

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["application_methods"] = [{
        "item_status": "present",
        "paragraph_index": 0,
        "evidence_quote": text,
        "source_value": text,
        "normalized_value": normalized,
        "review_reasons": [],
        "review_note": None,
    }]
    return intermediate, document_input


def test_unknown_null_field_dropped():
    """실제 응답 재현: 스키마에 없는 속성이 null이면 제거한다."""
    intermediate, document_input = _application_method_case({"restrictions": None})
    result = normalize_extraction(intermediate, document_input)
    normalized = result["fields"]["application_methods"][0]["normalized_value"]

    assert "restrictions" not in normalized
    assert sorted(normalized) == [
        "actor", "channel", "endpoint", "notes", "prohibited_channels",
    ]
    print("PASS: 스키마에 없는 null 속성 제거")


def test_unknown_field_with_value_rejected():
    """스키마에 없는 속성에 값이 있으면 버리지 않고 속성 이름을 밝혀 실패한다."""
    intermediate, document_input = _application_method_case(
        {"restrictions": "방문 접수 불가"}
    )

    try:
        normalize_extraction(intermediate, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "UNEXPECTED_FIELD"
        assert "restrictions" in str(exc)
        print("PASS: 값이 있는 미정의 속성은 이름을 밝혀 거부")
    else:
        raise AssertionError("스키마에 없는 속성이 통과했습니다.")
def test_null_array_fields_become_empty():
    """실제 응답 재현: 배열 속성에 null이 오면 빈 배열로 바꾼다."""
    intermediate, document_input = _application_method_case(
        {"prohibited_channels": None, "notes": None}
    )
    result = normalize_extraction(intermediate, document_input)
    normalized = result["fields"]["application_methods"][0]["normalized_value"]

    assert normalized["prohibited_channels"] == []
    assert normalized["notes"] is None   # 문자열 속성의 null은 그대로
    print("PASS: 배열 속성의 null을 빈 배열로 변환")
RELATIVE_SENTENCE = "선정자는 선정 통보 후 5일 이내에 참여 의사를 확인해야 합니다."
RELATIVE_VALUE = {
    "date_type": "relative_deadline",
    "start_iso": None,
    "end_iso": None,
    "timezone": None,
    "precision": "date",
    "conflict_values": [],
    "relative_to_event": "선정 통보",
    "offset_value": 5,
    "offset_unit": "day",
    "boundary": "within",
    "notes": None,
}


def _relative_document():
    return {
        "document_complete": True,
        "paragraphs": [
            {"text": "제목", "source_location": {"paragraph_index": 0}},
            {"text": RELATIVE_SENTENCE, "source_location": {"paragraph_index": 1}},
        ],
        "date_candidates": [{
            "source_text": "선정 통보 후 5일 이내",
            "source_location": {"paragraph_index": 1},
            "normalized_value": dict(RELATIVE_VALUE),
        }],
    }


def _relative_core():
    return {key: RELATIVE_VALUE[key] for key in ("date_type", "start_iso", "end_iso", "precision")}


def test_missing_deadline_completed_from_action():
    """실제 응답 재현: 행동에만 상대기한을 넣고 마감 목록에서 빠뜨리면 보완한다."""
    from ai.extraction_validator import validate_cross_field_consistency, validate_date_candidates

    document_input = _relative_document()
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["required_actions"] = [{
        "item_status": "present",
        "paragraph_index": 1,
        "evidence_quote": RELATIVE_SENTENCE,
        "source_value": RELATIVE_SENTENCE,
        "normalized_value": {
            "action": "참여 의사 확인",
            "timing_relation": "after_selection",
            "due_date": _relative_core(),
        },
        "review_reasons": [],
        "review_note": None,
    }]

    result = normalize_extraction(intermediate, document_input)
    deadlines = result["fields"]["final_deadlines"]

    assert len(deadlines) == 1 and deadlines[0]["item_status"] == "present"
    assert deadlines[0]["normalized_value"]["date_type"] == "relative_deadline"
    assert deadlines[0]["review_required"] is True
    assert "normalization_uncertain" in deadlines[0]["review_reasons"]

    action = result["fields"]["required_actions"][0]
    assert action["normalized_value"]["dependency_item_ids"] == [deadlines[0]["item_id"]]

    validate_cross_field_consistency(result)
    validate_date_candidates(result, document_input)
    print("PASS: 행동에만 있는 기한으로 마감 항목을 보완하고 검토 표시")


def test_deadline_linked_by_same_date():
    """인용문이 서로 포함되지 않아도 같은 문단의 같은 날짜면 연결한다."""
    from ai.extraction_validator import validate_cross_field_consistency

    def item(quote, normalized):
        return {
            "item_status": "present",
            "paragraph_index": 1,
            "evidence_quote": quote,
            "source_value": quote,
            "normalized_value": normalized,
            "review_reasons": [],
            "review_note": None,
        }

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [
        item("선정자는 선정 통보 후 5일 이내에", _relative_core()),
    ]
    intermediate["fields"]["required_actions"] = [
        item(
            "선정 통보 후 5일 이내에 참여 의사를 확인해야 합니다",
            {"action": "참여 의사 확인", "timing_relation": "unknown", "due_date": _relative_core()},
        ),
    ]

    result = normalize_extraction(intermediate, _relative_document())

    assert len(result["fields"]["final_deadlines"]) == 1   # 중복 보완 없음
    assert result["fields"]["required_actions"][0]["normalized_value"]["dependency_item_ids"] == ["DL-001"]
    validate_cross_field_consistency(result)
    print("PASS: 같은 문단의 같은 날짜로 마감 연결")
REFERENCED_DEADLINE = "신청서 제출 마감: 2027년 5월 10일 17:00"


def _referenced_deadline_case(action_text, texts, deadline_index):
    """실행사항(문단 1)과 다른 문단의 마감으로 구성된 문서를 만든다."""
    date_value = {
        "date_type": "exact_datetime",
        "start_iso": ISO_1,
        "end_iso": ISO_1,
        "timezone": "Asia/Seoul",
        "precision": "minute",
        "conflict_values": [],
        "relative_to_event": None,
        "offset_value": None,
        "offset_unit": None,
        "boundary": None,
        "notes": None,
    }
    core = {key: date_value[key] for key in ("date_type", "start_iso", "end_iso", "precision")}

    document_input = {
        "document_complete": True,
        "paragraphs": [
            {"text": text, "source_location": {"paragraph_index": i}}
            for i, text in enumerate(texts)
        ],
        "date_candidates": [{
            "source_text": "2027년 5월 10일 17:00",
            "source_location": {"paragraph_index": deadline_index},
            "normalized_value": date_value,
        }],
    }

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [{
        "item_status": "present",
        "paragraph_index": deadline_index,
        "evidence_quote": REFERENCED_DEADLINE,
        "source_value": REFERENCED_DEADLINE,
        "normalized_value": dict(core),
        "review_reasons": [],
        "review_note": None,
    }]
    intermediate["fields"]["required_actions"] = [{
        "item_status": "present",
        "paragraph_index": 1,
        "evidence_quote": action_text,
        "source_value": action_text,
        "normalized_value": {
            "action": "신청서 제출",
            "timing_relation": "unknown",
            "due_date": dict(core),
        },
        "review_reasons": [],
        "review_note": None,
    }]
    return intermediate, document_input


def test_explicitly_referenced_deadline_linked():
    """리뷰 #5 후속: '아래 일정 항목을 따릅니다'가 가리키는 다음 문단의 마감은 연결한다."""
    from ai.extraction_validator import validate_cross_field_consistency, validate_date_candidates

    action_text = "신청자는 신청서를 제출해야 합니다. 제출 기한은 아래 일정 항목을 따릅니다."
    intermediate, document_input = _referenced_deadline_case(
        action_text, ["제목", action_text, REFERENCED_DEADLINE], deadline_index=2,
    )

    result = normalize_extraction(intermediate, document_input)
    action = result["fields"]["required_actions"][0]

    assert action["normalized_value"]["dependency_item_ids"] == ["DOC-001", "DL-001"]
    assert len(result["fields"]["final_deadlines"]) == 1   # 중복 보완 없음
    validate_cross_field_consistency(result)
    validate_date_candidates(result, document_input)
    print("PASS: 명시적으로 참조한 다음 문단의 마감 연결")


def test_reference_direction_must_match():
    """'위 일정'이라고 했는데 마감이 아래 문단에 있으면 연결하지 않는다."""
    action_text = "제출 기한은 위 일정을 따릅니다."
    intermediate, document_input = _referenced_deadline_case(
        action_text, ["제목", action_text, REFERENCED_DEADLINE], deadline_index=2,
    )

    try:
        normalize_extraction(intermediate, document_input)
    except OutputValidationError as exc:
        assert exc.reason == "UNVERIFIED_DATE_CANDIDATE"
        print("PASS: 참조 방향과 다른 문단의 마감은 거부")
    else:
        raise AssertionError("참조 방향이 다른 마감이 due_date로 허용되었습니다.")


def test_non_reference_words_not_treated_as_reference():
    """'상위 항목' 같은 단어는 참조 표현으로 보지 않는다."""
    from ai.schedule_context import referenced_paragraphs

    paragraphs = [{"text": t} for t in ["상위 항목을 참고하세요.", "가", "나"]]
    assert referenced_paragraphs(paragraphs, 0) == []
    print("PASS: '상위 항목'은 참조 표현으로 보지 않음")
def _item(index, quote, normalized, status="present", reasons=None, note=None):
    return {
        "item_status": status,
        "paragraph_index": index,
        "evidence_quote": quote,
        "source_value": quote,
        "normalized_value": normalized,
        "review_reasons": reasons or [],
        "review_note": note,
    }


def _exact(iso):
    return {"date_type": "exact_datetime", "start_iso": iso, "end_iso": iso, "precision": "minute"}


def test_dependencies_in_multi_obligation_paragraph():
    """리뷰 #11 후속: 같은 문단의 서로 다른 의무는 각자의 서류·마감과만 연결한다."""
    from ai.extraction_validator import validate_cross_field_consistency

    text = "신청서는 2027년 5월 10일 17:00까지, 추천서는 2027년 5월 11일 18:00까지 제출해야 합니다."
    document_input = _doc(
        ["제목", text],
        [
            _candidate(1, "2027년 5월 10일 17:00", ISO_1),
            _candidate(1, "2027년 5월 11일 18:00", ISO_2),
        ],
    )

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [
        _item(1, text, _exact(ISO_1)),
        _item(1, text, _exact(ISO_2)),
    ]
    intermediate["fields"]["required_documents"] = [
        _item(1, text, {"name": "신청서", "requiredness": "required"}),
        _item(1, text, {"name": "추천서", "requiredness": "required"}),
    ]
    intermediate["fields"]["required_actions"] = [
        _item(1, text, {"action": "신청서 제출", "timing_relation": "unknown", "due_date": _exact(ISO_1)}),
        _item(1, text, {"action": "추천서 제출", "timing_relation": "unknown", "due_date": _exact(ISO_2)}),
    ]

    result = normalize_extraction(intermediate, document_input)
    dependencies = [
        action["normalized_value"]["dependency_item_ids"]
        for action in result["fields"]["required_actions"]
    ]

    assert dependencies == [["DOC-001", "DL-001"], ["DOC-002", "DL-002"]], dependencies
    validate_cross_field_consistency(result)
    print("PASS: 같은 문단의 서로 다른 의무를 각자의 서류·마감과 연결")


def test_document_dependency_restored():
    """리뷰 #11 후속: 기존 정상 예시처럼 서류 참조가 유지된다."""
    text = "신청자는 2027년 3월 10일 17:00까지 신청서를 제출해야 합니다."
    iso = "2027-03-10T17:00:00+09:00"
    document_input = _doc(["제목", text], [_candidate(1, "2027년 3월 10일 17:00", iso)])

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [_item(1, text, _exact(iso))]
    intermediate["fields"]["required_documents"] = [
        _item(1, text, {"name": "신청서", "requiredness": "required"}),
    ]
    intermediate["fields"]["required_actions"] = [
        _item(1, text, {"action": "신청서 제출", "timing_relation": "unknown", "due_date": _exact(iso)}),
    ]

    result = normalize_extraction(intermediate, document_input)
    dependencies = result["fields"]["required_actions"][0]["normalized_value"]["dependency_item_ids"]

    assert dependencies == ["DOC-001", "DL-001"], dependencies
    print("PASS: 서류와 마감 참조 모두 유지")


def test_document_dependency_uses_action_name():
    """한 문장에 서류가 여러 개면 행동에 이름이 있는 서류만 연결한다."""
    text = "신분증은 제출해야 하고, 통장사본은 제출하지 않아도 됩니다."
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["required_documents"] = [
        _item(1, text, {"name": "신분증", "requiredness": "required"}),
        _item(1, text, {"name": "통장사본", "requiredness": "optional"}),
    ]
    intermediate["fields"]["required_actions"] = [
        _item(1, text, {"action": "신분증 제출", "timing_relation": "unknown"}),
    ]

    result = normalize_extraction(intermediate, _doc(["제목", text], []))
    dependencies = result["fields"]["required_actions"][0]["normalized_value"]["dependency_item_ids"]

    assert dependencies == ["DOC-001"], dependencies
    print("PASS: 행동에 이름이 있는 서류만 연결")


def test_unresolved_due_date_requires_review():
    """리뷰 #10 후속: 기한이 언급됐지만 확정되지 않은 행동은 검토 대상이다."""
    from ai.extraction_validator import validate_cross_field_consistency

    text = "신청자는 6월 15일까지 참여 의사를 확인해야 합니다."
    document_input = _doc(["제목", text], [])

    # 1. 근거 부족 마감에 연결, 모델은 행동에 검토 사유를 쓰지 않음
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [
        _item(
            1, "6월 15일까지", None,
            status="insufficient_evidence",
            reasons=["evidence_insufficient", "date_incomplete"],
            note="연도가 없어 마감일을 확정할 수 없습니다.",
        ),
    ]
    intermediate["fields"]["required_actions"] = [
        _item(1, text, {"action": "참여 의사 확인", "timing_relation": "unknown"}),
    ]

    result = normalize_extraction(intermediate, document_input)
    action = result["fields"]["required_actions"][0]

    assert action["normalized_value"]["due_date"] is None
    assert action["review_required"] is True
    assert {"evidence_insufficient", "date_incomplete"} <= set(action["review_reasons"])
    assert action["review_note"]
    validate_cross_field_consistency(result)
    print("PASS: 근거 부족 마감에 연결된 행동은 검토 대상")

    # 2. 마감 항목을 빠뜨렸어도 행동 인용문에 기한이 있으면 검토 대상
    intermediate["fields"]["final_deadlines"] = []
    result = normalize_extraction(intermediate, document_input)
    assert result["fields"]["required_actions"][0]["review_required"] is True
    print("PASS: 기한 표현이 있는 미확정 행동은 검토 대상")

    # 3. 기한 언급이 없는 행동은 검토를 추가하지 않는다
    plain = "신청자는 관련 증빙을 제출해야 합니다."
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["required_actions"] = [
        _item(1, plain, {"action": "관련 증빙 제출", "timing_relation": "unknown"}),
    ]
    result = normalize_extraction(intermediate, _doc(["제목", plain], []))
    assert result["fields"]["required_actions"][0]["review_required"] is False
    print("PASS: 기한 언급이 없는 행동에는 검토를 추가하지 않음")


def test_unresolved_due_date_gate_in_validator():
    """검토 표시 없이 근거 부족 마감에만 연결된 행동은 validator가 거부한다."""
    from ai.extraction_validator import validate_cross_field_consistency

    result = {"fields": {field: [] for field in FIELDS}}
    result["fields"]["final_deadlines"] = [{
        "item_id": "DL-001",
        "item_status": "insufficient_evidence",
        "normalized_value": None,
    }]
    result["fields"]["required_actions"] = [{
        "item_id": "ACT-001",
        "item_status": "present",
        "review_required": False,
        "normalized_value": {"due_date": None, "dependency_item_ids": ["DL-001"]},
    }]

    try:
        validate_cross_field_consistency(result)
    except OutputValidationError as exc:
        assert exc.reason == "CROSS_FIELD_INCONSISTENT"
        print("PASS: 미확정 기한 행동의 검토 누락을 validator가 거부")
    else:
        raise AssertionError("검토 표시 없는 미확정 기한 행동이 통과했습니다.")

TWO_ACTIONS_TEXT = "신청서는 2027년 3월 9일 17:00까지 제출해야 합니다."
TWO_ACTIONS_ISO = "2027-03-09T17:00:00+09:00"

def _full_candidate(index, source_text, iso):
    """validator의 날짜 후보 검증까지 통과하도록 기본값을 모두 채운 후보."""
    return {
        "source_text": source_text,
        "source_location": {"paragraph_index": index},
        "normalized_value": {
            "date_type": "exact_datetime",
            "start_iso": iso,
            "end_iso": iso,
            "timezone": "Asia/Seoul",
            "precision": "minute",
            "conflict_values": [],
            "relative_to_event": None,
            "offset_value": None,
            "offset_unit": None,
            "boundary": None,
            "notes": None,
        },
    }

def _documents_summary(result):
    return [
        (
            item["item_status"],
            (item["normalized_value"] or {}).get("name"),
            (item["normalized_value"] or {}).get("requiredness"),
            item["review_required"],
        )
        for item in result["fields"]["required_documents"]
    ]


def test_missing_document_completed_from_action():
    """3차 리뷰: 행동에만 '신청서 제출'이 있고 서류가 빠지면 보완하고 연결한다."""
    from ai.extraction_validator import (
        validate_cross_field_consistency,
        validate_date_candidates,
        validate_source_evidence,
    )

    document_input = _doc(
        ["제목", TWO_ACTIONS_TEXT],
        [_full_candidate(1, "2027년 3월 9일 17:00", TWO_ACTIONS_ISO)],    )
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [
        _item(1, TWO_ACTIONS_TEXT, _exact(TWO_ACTIONS_ISO)),
    ]
    intermediate["fields"]["required_actions"] = [
        _item(1, TWO_ACTIONS_TEXT, {
            "action": "신청서 제출",
            "timing_relation": "unknown",
            "due_date": _exact(TWO_ACTIONS_ISO),
        }),
    ]

    result = normalize_extraction(intermediate, document_input)

    assert _documents_summary(result) == [("present", "신청서", "required", True)]
    document = result["fields"]["required_documents"][0]
    assert "normalization_uncertain" in document["review_reasons"]

    action = result["fields"]["required_actions"][0]
    assert action["normalized_value"]["dependency_item_ids"] == ["DOC-001", "DL-001"]

    validate_source_evidence(result, document_input)
    validate_date_candidates(result, document_input)
    validate_cross_field_consistency(result)
    print("PASS: 행동에만 있는 서류를 보완하고 서류·마감과 연결")


def test_missing_document_completed_cross_paragraph():
    """3차 리뷰: 다른 문단 일정을 참조하는 경우에도 서류를 보완하고 연결한다."""
    action_text = "신청자는 신청서를 제출해야 합니다. 제출 기한은 아래 일정 항목을 따릅니다."
    deadline_text = "신청서 제출 마감: 2027년 3월 9일 17:00"
    document_input = _doc(
        ["제목", action_text, deadline_text],
        [_full_candidate(2, "2027년 3월 9일 17:00", TWO_ACTIONS_ISO)],    )
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["final_deadlines"] = [
        _item(2, deadline_text, _exact(TWO_ACTIONS_ISO)),
    ]
    intermediate["fields"]["required_actions"] = [
        _item(1, action_text, {
            "action": "신청서 제출",
            "timing_relation": "unknown",
            "due_date": _exact(TWO_ACTIONS_ISO),
        }),
    ]

    result = normalize_extraction(intermediate, document_input)

    assert _documents_summary(result) == [("present", "신청서", "required", True)]
    action = result["fields"]["required_actions"][0]
    assert action["normalized_value"]["dependency_item_ids"] == ["DOC-001", "DL-001"]
    print("PASS: 다른 문단 참조 행동에서도 서류 보완·연결")


def test_document_completion_skipped_when_not_certain():
    """서류명을 확실히 알 수 없거나 이미 있으면 보완하지 않는다."""
    cases = [
        # (설명, 문단들, 기존 서류, 행동 문단, 행동 인용, 행동 이름)
        ("이미 추출된 서류", ["제목", TWO_ACTIONS_TEXT],
         [_item(1, TWO_ACTIONS_TEXT, {"name": "신청서", "requiredness": "required"})],
         1, TWO_ACTIONS_TEXT, "신청서 제출"),
        ("다른 문단에 같은 서류", ["제목", "제출 서류: 신청서", TWO_ACTIONS_TEXT],
         [_item(1, "제출 서류: 신청서", {"name": "신청서", "requiredness": "required"})],
         2, TWO_ACTIONS_TEXT, "신청서 제출"),
        ("일반 표현", ["제목", "신청자는 관련 증빙을 제출해야 합니다."], [],
         1, "신청자는 관련 증빙을 제출해야 합니다.", "관련 증빙 제출"),
        ("여러 서류 묶음", ["제목", "신청서 및 추천서를 제출해야 합니다."], [],
         1, "신청서 및 추천서를 제출해야 합니다.", "신청서 및 추천서 제출"),
        ("인용문에 없는 서류명", ["제목", "선정자는 참여 의사를 확인해야 합니다."], [],
         1, "선정자는 참여 의사를 확인해야 합니다.", "서약서 제출"),
        ("부정 표현", ["제목", "통장사본은 제출하지 않아도 됩니다."], [],
         1, "통장사본은 제출하지 않아도 됩니다.", "통장사본 제출"),
    ]

    for description, texts, documents, index, quote, action_name in cases:
        intermediate = {"fields": {field: [] for field in FIELDS}}
        intermediate["fields"]["required_documents"] = documents
        intermediate["fields"]["required_actions"] = [
            _item(index, quote, {"action": action_name, "timing_relation": "unknown"}),
        ]

        result = normalize_extraction(intermediate, _doc(texts, []))
        present_documents = [
            item for item in result["fields"]["required_documents"]
            if item["item_status"] == "present"
        ]

        assert len(present_documents) == len(documents), (description, _documents_summary(result))
        assert not any(item["review_required"] for item in present_documents), description

    print("PASS: 서류명이 불확실하거나 이미 있으면 보완하지 않음")


def test_document_completion_unknown_without_obligation():
    """원문에 제출 의무 표현이 없으면 보완한 서류는 unknown이다."""
    text = "신청서는 온라인으로 제출합니다."
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["required_actions"] = [
        _item(1, text, {"action": "신청서 제출", "timing_relation": "unknown"}),
    ]

    result = normalize_extraction(intermediate, _doc(["제목", text], []))
    assert _documents_summary(result) == [("present", "신청서", "unknown", True)]
    print("PASS: 의무 표현이 없으면 보완 서류는 unknown")


if __name__ == "__main__":
    main()
    test_relative_deadline_recovery()
    test_action_source_repair()
    test_review_reason_alias()
    test_rejects_document_quote_that_reverses_obligation()
    test_separate_recruitment_deadlines()
    test_missing_date_candidates_rejected()
    test_unverified_conflict_dates_rejected()
    test_separate_rounds_explicit_conflict_rejected()
    test_invalid_source_location_rejected()
    test_source_value_not_in_source_rejected()
    test_due_date_dependency_mismatch()
    test_due_date_dependency_match()
    test_relative_due_date_dependency_mismatch()
    test_source_location_checked_for_every_paragraph()
    test_rejects_document_quote_with_character_substitution()
    test_date_candidate_from_other_paragraph_rejected()
    test_validator_conflict_rules()
    test_normalizer_explicit_conflict_other_obligation_rejected()
    test_different_sections_not_conflict()
    test_inline_recruitment_round_not_conflict()
    test_recruitment_round_from_section_name()
    test_time_unspecified_deadline_contract()
    test_alternative_documents_without_group_rejected()
    test_alternative_documents_with_group_pass()
    test_all_of_documents_not_flagged()
    test_due_date_without_dependency_rejected()
    test_due_date_from_other_paragraph_rejected()
    test_conflict_without_values_recovered_from_candidates()
    test_model_dependency_ids_replaced_by_python()
    test_round_heading_with_suffix_not_conflict()
    test_same_paragraph_different_obligations_not_conflict()
    test_multi_round_sentence_is_not_heading()
    test_negated_obligation_not_required()
    test_negated_obligation_gate_in_validator()
    test_quote_repair_skips_negated_obligation()
    test_unknown_null_field_dropped()
    test_unknown_field_with_value_rejected()
    test_null_array_fields_become_empty()
    test_missing_deadline_completed_from_action()
    test_deadline_linked_by_same_date()
    test_explicitly_referenced_deadline_linked()
    test_reference_direction_must_match()
    test_non_reference_words_not_treated_as_reference()
    test_dependencies_in_multi_obligation_paragraph()
    test_document_dependency_restored()
    test_document_dependency_uses_action_name()
    test_unresolved_due_date_requires_review()
    test_unresolved_due_date_gate_in_validator()
    test_missing_document_completed_from_action()
    test_missing_document_completed_cross_paragraph()
    test_document_completion_skipped_when_not_certain()
    test_document_completion_unknown_without_obligation()
