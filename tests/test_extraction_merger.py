"""규칙 후보와 Gemini 중간값의 결정론적 review-first 결합 테스트."""

from __future__ import annotations

from copy import deepcopy
import json

import pytest

from ai.extraction_errors import OutputValidationError
from ai.extraction_merger import merge_extraction
from ai.extraction_normalizer import (
    FIELDS,
    _complete_documents_from_actions,
    _propagate_conflicts_to_actions,
    normalize_extraction,
)
from ai.extraction_validator import (
    validate_cross_field_consistency,
    validate_date_candidates,
)
from ai.gemini_extractor import parse_gemini_json, validate_extraction_result
from ai.schedule_context import obligation_key
from extraction import (
    ExtractionInputConfig,
    PreprocessingMode,
    adapt_extraction_input,
    collect_verified_review_sources,
    restore_extraction_sources,
)
from ai.result_contract import build_review_evidence, validate_analysis_result_semantics
from preprocessing import build_common_document


def adapted_document(*texts: str):
    parsed = {
        "status": "success",
        "file_type": "hwp",
        "result": {
            "blocks": [
                {"text": text, "location": f"Section0/paragraph_{index + 1}"}
                for index, text in enumerate(texts)
            ]
        },
    }
    adapted = adapt_extraction_input(
        build_common_document(parsed),
        document_id="run/merge-test",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    assert adapted.status == "ready"
    return adapted


def exact_date(value: str) -> dict:
    return {
        "date_type": "exact_date",
        "start_iso": value,
        "end_iso": value,
        "timezone": None,
        "precision": "date",
        "conflict_values": [],
        "notes": None,
    }


def intermediate(field_name: str, items: list[dict]) -> dict:
    fields = {field: [] for field in FIELDS}
    fields[field_name] = items
    return {"fields": fields}


def present_date(index: int, quote: str, value: str) -> dict:
    return {
        "item_status": "present",
        "paragraph_index": index,
        "source_value": quote,
        "evidence_quote": quote,
        "normalized_value": exact_date(value),
        "review_reasons": [],
        "review_note": None,
    }


def field_item(merged, field_name: str, number: int = 0) -> dict:
    return merged.result["fields"][field_name][number]


def trace_item(merged, field_name: str, number: int = 0) -> dict:
    item_id = field_item(merged, field_name, number)["item_id"]
    return next(
        record
        for record in merged.merge_trace["records"]
        if record["field_name"] == field_name and record["item_id"] == item_id
    )


def test_iso_dates_are_removed_from_same_obligation_key():
    paragraphs = [
        {
            "text": "신청서 제출 마감은 2027-05-10T17:00+09:00입니다.",
            "source_location": {"section": "접수"},
        },
        {
            "text": "신청서 제출 마감은 2027-05-11T17:00+09:00입니다.",
            "source_location": {"section": "접수"},
        },
    ]

    assert obligation_key(paragraphs, 0, "2027-05-10T17:00+09:00") == obligation_key(
        paragraphs,
        1,
        "2027-05-11T17:00+09:00",
    )


def test_korean_datetime_evidence_for_same_obligation_becomes_real_conflict():
    first = "신청서 제출 마감은 2027년 5월 10일 17시 00분입니다."
    second = "신청서 제출 마감은 2027년 5월 11일 오후 6시 00분입니다."
    adapted = adapted_document(first, second)
    candidates = adapted.document_input["date_candidates"]
    raw_items = []

    for index, (quote, candidate) in enumerate(zip((first, second), candidates)):
        item = present_date(index, quote, "2027-05-10")
        item["normalized_value"] = deepcopy(candidate["normalized_value"])
        raw_items.append(item)

    merged = merge_extraction(
        intermediate("final_deadlines", raw_items),
        adapted.document_input,
    )

    for item in merged.result["fields"]["final_deadlines"]:
        assert item["normalized_value"]["date_type"] == "conflict"
        assert item["normalized_value"]["conflict_values"] == [
            "2027-05-10T17:00:00+09:00",
            "2027-05-11T18:00:00+09:00",
        ]
    restored = restore_extraction_sources(merged.result, adapted)
    review_sources = collect_verified_review_sources(restored, adapted)
    assert all(len(review_sources[item["item_id"]]) == 1 for item in restored["fields"]["final_deadlines"])
    coverage = {"status": "complete", "issues": []}
    review_evidence = build_review_evidence(
        restored["fields"], coverage, review_sources=review_sources,
    )
    assert not validate_analysis_result_semantics({
        "fields": restored["fields"],
        "coverage": coverage,
        "review_evidence": review_evidence,
    })


def test_cross_field_due_date_accepts_equivalent_aware_iso_spelling():
    deadline_value = {
        **exact_date("2027-05-10"),
        "date_type": "exact_datetime",
        "start_iso": "2027-05-10T08:00:00Z",
        "end_iso": "2027-05-10T08:00:00Z",
        "timezone": "Asia/Seoul",
        "precision": "minute",
    }
    due_value = deepcopy(deadline_value)
    due_value["start_iso"] = "2027-05-10T17:00+09:00"
    due_value["end_iso"] = "2027-05-10T17:00+09:00"
    result = {
        "fields": {
            "final_deadlines": [
                {
                    "item_id": "DL-001",
                    "item_status": "present",
                    "normalized_value": deadline_value,
                }
            ],
            "required_documents": [],
            "required_actions": [
                {
                    "item_id": "ACT-001",
                    "item_status": "present",
                    "normalized_value": {
                        "dependency_item_ids": ["DL-001"],
                        "due_date": due_value,
                    },
                }
            ],
        }
    }

    validate_cross_field_consistency(result)


def test_conflict_propagation_uses_semantic_iso_set_equality():
    first_conflict = {
        "date_type": "conflict",
        "start_iso": None,
        "end_iso": None,
        "timezone": None,
        "precision": "minute",
        "conflict_values": [
            "2027-05-10T17:00+09:00",
            "2027-05-10T18:00+09:00",
        ],
        "notes": None,
    }
    equivalent_conflict = deepcopy(first_conflict)
    equivalent_conflict["conflict_values"] = [
        "2027-05-10T08:00Z",
        "2027-05-10T10:00+01:00",
    ]
    output = {
        "fields": {
            "final_deadlines": [
                {
                    "item_id": "DL-001",
                    "item_status": "present",
                    "normalized_value": first_conflict,
                    "source_value": "신청서 제출 마감은 2027년 5월 10일입니다.",
                    "evidence_quote": "신청서 제출 마감은 2027년 5월 10일입니다.",
                    "source_location": {"paragraph_index": 0},
                },
                {
                    "item_id": "DL-002",
                    "item_status": "present",
                    "normalized_value": equivalent_conflict,
                    "source_value": "신청서 제출 마감은 2027년 5월 11일입니다.",
                    "evidence_quote": "신청서 제출 마감은 2027년 5월 11일입니다.",
                    "source_location": {"paragraph_index": 1},
                },
            ],
            "required_actions": [
                {
                    "item_status": "present",
                    "source_value": "신청서 제출 마감은 2027년 5월 10일입니다.",
                    "evidence_quote": "신청서 제출 마감은 2027년 5월 10일입니다.",
                    "normalized_value": {
                        "action": "신청서 제출",
                        "dependency_item_ids": ["DL-001"],
                        "due_date": None,
                    },
                    "source_location": {"paragraph_index": 0},
                    "review_reasons": [],
                    "review_required": False,
                    "review_note": None,
                }
            ],
        }
    }

    paragraphs = [
        {
            "text": "신청서 제출 마감은 2027년 5월 10일입니다.",
            "source_location": {"paragraph_index": 0},
        },
        {
            "text": "신청서 제출 마감은 2027년 5월 11일입니다.",
            "source_location": {"paragraph_index": 1},
        },
    ]

    _propagate_conflicts_to_actions(output, paragraphs)

    action = output["fields"]["required_actions"][0]
    assert action["normalized_value"]["dependency_item_ids"] == ["DL-001", "DL-002"]
    assert action["normalized_value"]["due_date"] == first_conflict


def test_completed_document_name_is_not_written_to_info_log(caplog):
    secret_name = "민감신청서"
    output = {
        "fields": {
            "required_documents": [],
            "required_actions": [
                {
                    "item_status": "present",
                    "evidence_quote": f"{secret_name}를 제출해야 합니다.",
                    "source_location": {"paragraph_index": 0},
                    "normalized_value": {"action": f"{secret_name} 제출"},
                }
            ],
        }
    }
    paragraphs = [{"text": f"{secret_name}를 제출해야 합니다."}]

    with caplog.at_level("INFO"):
        _complete_documents_from_actions(output, paragraphs)

    assert secret_name not in caplog.text


def test_rule_and_gemini_agreement_uses_grounded_candidate():
    adapted = adapted_document("신청 마감은 2027-03-01입니다.")
    raw = intermediate(
        "final_deadlines",
        [present_date(0, "신청 마감은 2027-03-01입니다.", "2027-03-01")],
    )

    merged = merge_extraction(raw, adapted.document_input)

    item = field_item(merged, "final_deadlines")
    trace = trace_item(merged, "final_deadlines")
    assert item["normalized_value"]["start_iso"] == "2027-03-01"
    assert trace["decision_code"] == "RULE_GEMINI_AGREEMENT"
    assert trace["rule_candidate_ids"] == ["C-001"]
    assert "merge_trace" not in merged.result
    validate_extraction_result(merged.result)


def test_strict_normalizer_does_not_treat_open_deadline_boundary_as_exact_date():
    quote = "신청 마감은 2027년 3월 1일까지입니다."
    adapted = adapted_document(quote)
    raw = intermediate(
        "final_deadlines",
        [present_date(0, quote, "2027-03-01")],
    )

    with pytest.raises(OutputValidationError) as exc_info:
        normalize_extraction(raw, adapted.document_input)

    assert exc_info.value.reason == "UNVERIFIED_DATE_CANDIDATE"


def test_strict_period_conflict_cannot_be_grounded_by_open_boundaries():
    quote = (
        "신청서 제출 기간은 2027년 3월 1일까지이며, "
        "신청서 제출 기간은 2027년 3월 2일까지입니다."
    )
    adapted = adapted_document(quote)
    item = present_date(0, quote, "2027-03-01")
    item["normalized_value"] = {
        "date_type": "conflict",
        "start_iso": None,
        "end_iso": None,
        "timezone": None,
        "precision": "date",
        "conflict_values": ["2027-03-01", "2027-03-02"],
        "notes": None,
    }

    with pytest.raises(OutputValidationError) as exc_info:
        normalize_extraction(intermediate("periods", [item]), adapted.document_input)

    assert exc_info.value.reason == "UNVERIFIED_DATE_CONFLICT"


def test_conflict_rejects_two_iso_spellings_of_the_same_instant():
    quote = "신청서 제출 마감은 2027년 5월 10일 17시입니다."
    adapted = adapted_document(quote)
    conflict_value = {
        "date_type": "conflict",
        "start_iso": None,
        "end_iso": None,
        "timezone": "+09:00",
        "precision": "minute",
        "conflict_values": [
            "2027-05-10T17:00+09:00",
            "2027-05-10T17:00:00+09:00",
        ],
        "notes": None,
    }
    raw_item = present_date(0, quote, "2027-05-10T17:00+09:00")
    raw_item["normalized_value"] = conflict_value

    with pytest.raises(OutputValidationError) as normalizer_error:
        normalize_extraction(
            intermediate("final_deadlines", [raw_item]),
            adapted.document_input,
        )
    assert normalizer_error.value.reason == "UNVERIFIED_DATE_CONFLICT"

    final_item = {
        "item_id": "DDL-001",
        "item_status": "present",
        "source_location": adapted.document_input["paragraphs"][0]["source_location"],
        "evidence_quote": quote,
        "normalized_value": conflict_value,
    }
    with pytest.raises(OutputValidationError) as validator_error:
        validate_date_candidates(
            {"fields": {"final_deadlines": [final_item]}},
            adapted.document_input,
        )
    assert validator_error.value.reason == "DATE_CANDIDATE_MISMATCH"


def test_automatic_conflict_deduplicates_equivalent_iso_spellings():
    quote = "신청서 제출 마감은 2027-05-10 17:00입니다."
    adapted = adapted_document(quote, quote)
    document_input = deepcopy(adapted.document_input)
    second_value = document_input["date_candidates"][1]["normalized_value"]
    second_value["start_iso"] = "2027-05-10T08:00:00Z"
    second_value["end_iso"] = "2027-05-10T08:00:00Z"

    items = []
    for index, candidate in enumerate(document_input["date_candidates"]):
        item = present_date(index, quote, "2027-05-10")
        item["normalized_value"] = deepcopy(candidate["normalized_value"])
        items.append(item)

    result = normalize_extraction(
        intermediate("final_deadlines", items),
        document_input,
    )

    assert [
        item["normalized_value"]["date_type"]
        for item in result["fields"]["final_deadlines"]
    ] == ["exact_datetime", "exact_datetime"]


def test_iso_formatted_distinct_evidence_same_obligation_becomes_conflict():
    first = "신청서 제출 마감은 2027-05-10입니다."
    second = "신청서 제출 마감은 2027-05-11입니다."
    adapted = adapted_document(first, second)
    raw = intermediate(
        "final_deadlines",
        [
            present_date(0, first, "2027-05-10"),
            present_date(1, second, "2027-05-11"),
        ],
    )

    merged = merge_extraction(raw, adapted.document_input)

    for item in merged.result["fields"]["final_deadlines"]:
        assert item["normalized_value"]["date_type"] == "conflict"
        assert item["normalized_value"]["conflict_values"] == [
            "2027-05-10",
            "2027-05-11",
        ]


def test_validator_rejects_semantic_duplicate_with_another_conflict_value():
    quote = "신청서 제출 마감은 2027-05-10 17:00 또는 2027-05-11 18:00입니다."
    adapted = adapted_document(quote)
    item = {
        "item_id": "DDL-001",
        "item_status": "present",
        "source_location": adapted.document_input["paragraphs"][0]["source_location"],
        "evidence_quote": quote,
        "normalized_value": {
            "date_type": "conflict",
            "start_iso": None,
            "end_iso": None,
            "timezone": "+09:00",
            "precision": "minute",
            "conflict_values": [
                "2027-05-10T17:00+09:00",
                "2027-05-10T17:00:00+09:00",
                "2027-05-11T18:00+09:00",
            ],
            "notes": None,
        },
    }

    with pytest.raises(OutputValidationError) as exc_info:
        validate_date_candidates(
            {"fields": {"final_deadlines": [item]}},
            adapted.document_input,
        )

    assert exc_info.value.reason == "DATE_CANDIDATE_MISMATCH"


def test_missing_rule_candidate_keeps_direct_gemini_value_with_review():
    adapted = adapted_document("Application closes March 1, 2027.")
    quote = "Application closes March 1, 2027."
    raw = intermediate(
        "final_deadlines",
        [present_date(0, quote, "2027-03-01")],
    )
    assert adapted.document_input["date_candidates"] == []

    merged = merge_extraction(raw, adapted.document_input)

    item = field_item(merged, "final_deadlines")
    trace = trace_item(merged, "final_deadlines")
    assert item["item_status"] == "present"
    assert item["normalized_value"]["start_iso"] == "2027-03-01"
    assert "normalization_uncertain" in item["review_reasons"]
    assert trace["decision_code"] == "GEMINI_ONLY_DIRECT_EVIDENCE"
    assert trace["rule_candidate_ids"] == []
    validate_extraction_result(merged.result)


def test_single_expression_normalization_mismatch_becomes_ambiguous_not_conflict():
    adapted = adapted_document("신청 마감은 2027-03-01입니다.")
    quote = "신청 마감은 2027-03-01입니다."
    raw = intermediate(
        "final_deadlines",
        [present_date(0, quote, "2027-03-02")],
    )

    merged = merge_extraction(raw, adapted.document_input)

    item = field_item(merged, "final_deadlines")
    trace = trace_item(merged, "final_deadlines")
    assert item["item_status"] == "present"
    assert item["normalized_value"]["date_type"] == "ambiguous"
    assert item["normalized_value"]["start_iso"] is None
    assert item["normalized_value"]["end_iso"] is None
    assert item["normalized_value"]["conflict_values"] == []
    assert "normalization_uncertain" in item["review_reasons"]
    assert trace["decision_code"] == "NORMALIZATION_UNRESOLVED"
    assert trace["gemini_value"]["start_iso"] == "2027-03-02"
    assert trace["rule_values"][0]["normalized_value"]["start_iso"] == "2027-03-01"
    validate_extraction_result(merged.result)


@pytest.mark.parametrize(
    "label",
    [
        "신청서 제출 마감",
        "보완서류 제출 마감",
    ],
)
def test_distinct_evidence_for_same_obligation_becomes_source_conflict(label):
    first = f"{label}은 2027년 3월 1일입니다."
    second = f"{label}은 2027년 3월 2일입니다."
    adapted = adapted_document(first, second)
    raw = intermediate(
        "final_deadlines",
        [
            present_date(0, first, "2027-03-01"),
            present_date(1, second, "2027-03-02"),
        ],
    )

    merged = merge_extraction(raw, adapted.document_input)

    for number in (0, 1):
        item = field_item(merged, "final_deadlines", number)
        trace = trace_item(merged, "final_deadlines", number)
        assert item["normalized_value"]["date_type"] == "conflict"
        assert item["normalized_value"]["conflict_values"] == [
            "2027-03-01",
            "2027-03-02",
        ]
        assert trace["decision_code"] == "SOURCE_CONFLICT"
        assert trace["rule_candidate_ids"] == ["C-001", "C-002"]
    validate_extraction_result(merged.result)


def test_different_obligations_do_not_become_conflict():
    first = "신청서 제출 마감은 2027년 3월 1일입니다."
    second = "보완서류 제출 마감은 2027년 3월 2일입니다."
    adapted = adapted_document(first, second)
    merged = merge_extraction(
        intermediate(
            "final_deadlines",
            [
                present_date(0, first, "2027-03-01"),
                present_date(1, second, "2027-03-02"),
            ],
        ),
        adapted.document_input,
    )

    assert [
        item["normalized_value"]["date_type"]
        for item in merged.result["fields"]["final_deadlines"]
    ] == ["exact_date", "exact_date"]
    assert [
        trace_item(merged, "final_deadlines", number)["decision_code"]
        for number in (0, 1)
    ] == ["RULE_GEMINI_AGREEMENT", "RULE_GEMINI_AGREEMENT"]


def test_missing_rule_candidate_does_not_change_real_insufficient_evidence():
    quote = "마감일은 추후 공지합니다."
    adapted = adapted_document(quote)
    raw_item = {
        "item_status": "insufficient_evidence",
        "paragraph_index": 0,
        "source_value": quote,
        "evidence_quote": quote,
        "normalized_value": None,
        "review_reasons": ["evidence_insufficient"],
        "review_note": "문서에 구체적인 날짜가 없습니다.",
    }

    merged = merge_extraction(
        intermediate("final_deadlines", [raw_item]),
        adapted.document_input,
    )

    item = field_item(merged, "final_deadlines")
    assert item["item_status"] == "insufficient_evidence"
    assert item["normalized_value"] is None
    assert trace_item(merged, "final_deadlines")["decision_code"] == (
        "NORMALIZATION_UNRESOLVED"
    )


def test_missing_candidate_without_direct_date_does_not_keep_invented_value():
    quote = "마감일은 추후 공지합니다."
    adapted = adapted_document(quote)
    raw = intermediate(
        "final_deadlines",
        [present_date(0, quote, "2099-12-31")],
    )

    merged = merge_extraction(raw, adapted.document_input)

    item = field_item(merged, "final_deadlines")
    assert item["item_status"] == "insufficient_evidence"
    assert item["normalized_value"] is None
    assert "evidence_insufficient" in item["review_reasons"]
    assert trace_item(merged, "final_deadlines")["gemini_value"]["start_iso"] == (
        "2099-12-31"
    )


def test_missing_candidate_and_unrelated_quote_rejects_invented_date():
    quote = "이 문서는 일반 안내문입니다."
    adapted = adapted_document(quote)
    raw = intermediate(
        "final_deadlines",
        [present_date(0, quote, "2099-12-31")],
    )

    with pytest.raises(OutputValidationError) as error:
        merge_extraction(raw, adapted.document_input)
    assert error.value.reason == "DATE_VALUE_NOT_IN_SOURCE"


def test_referenced_deadline_candidate_keeps_action_due_date_and_dependency():
    action_quote = "신청자는 신청서를 제출해야 합니다. 제출 기한은 아래 일정 항목을 따릅니다."
    deadline_quote = "신청서 제출 마감은 2027년 3월 9일입니다."
    adapted = adapted_document(action_quote, deadline_quote)
    raw = intermediate(
        "final_deadlines",
        [present_date(1, deadline_quote, "2027-03-09")],
    )
    raw["fields"]["required_actions"] = [
        {
            "item_status": "present",
            "paragraph_index": 0,
            "source_value": action_quote,
            "evidence_quote": action_quote,
            "normalized_value": {
                "action": "신청서 제출",
                "timing_relation": "unknown",
                "due_date": exact_date("2027-03-09"),
            },
            "review_reasons": [],
            "review_note": None,
        }
    ]

    merged = merge_extraction(raw, adapted.document_input)

    action = field_item(merged, "required_actions")
    assert action["normalized_value"]["due_date"]["start_iso"] == "2027-03-09"
    assert action["normalized_value"]["dependency_item_ids"] == ["DOC-001", "DL-001"]
    trace = trace_item(merged, "required_actions")
    assert trace["decision_code"] == "RULE_GEMINI_AGREEMENT"
    assert trace["rule_candidate_ids"] == ["C-001"]


def test_missing_candidate_timezone_contradiction_becomes_ambiguous():
    quote = "Deadline: March 1, 2027 at 09:00 EST."
    adapted = adapted_document(quote)
    raw_item = present_date(0, quote, "2027-03-01")
    raw_item["normalized_value"] = {
        "date_type": "exact_datetime",
        "start_iso": "2027-03-01T09:00:00+09:00",
        "end_iso": "2027-03-01T09:00:00+09:00",
        "timezone": "Asia/Seoul",
        "precision": "minute",
        "conflict_values": [],
        "notes": None,
    }

    merged = merge_extraction(
        intermediate("final_deadlines", [raw_item]),
        adapted.document_input,
    )

    item = field_item(merged, "final_deadlines")
    assert item["normalized_value"]["date_type"] == "ambiguous"
    assert item["normalized_value"]["timezone"] is None
    assert trace_item(merged, "final_deadlines")["decision_code"] == (
        "NORMALIZATION_UNRESOLVED"
    )


def test_numeric_offset_does_not_invent_named_timezone():
    quote = "Deadline: March 1, 2027 at 09:00 -05:00."
    adapted = adapted_document(quote)
    raw_item = present_date(0, quote, "2027-03-01")
    raw_item["normalized_value"] = {
        "date_type": "exact_datetime",
        "start_iso": "2027-03-01T09:00:00-05:00",
        "end_iso": "2027-03-01T09:00:00-05:00",
        "timezone": "EST",
        "precision": "minute",
        "conflict_values": [],
        "notes": None,
    }

    merged = merge_extraction(
        intermediate("final_deadlines", [raw_item]),
        adapted.document_input,
    )

    item = field_item(merged, "final_deadlines")
    assert item["normalized_value"]["date_type"] == "ambiguous"
    assert item["normalized_value"]["timezone"] is None
    assert trace_item(merged, "final_deadlines")["decision_code"] == (
        "NORMALIZATION_UNRESOLVED"
    )


def test_missing_candidate_relative_component_contradiction_becomes_ambiguous():
    quote = "Submit 5 days after selection notice."
    adapted = adapted_document(quote)
    raw_item = present_date(0, quote, "2027-03-01")
    raw_item["normalized_value"] = {
        "date_type": "relative_deadline",
        "start_iso": None,
        "end_iso": None,
        "timezone": None,
        "precision": "unknown",
        "conflict_values": [],
        "notes": None,
        "relative_to_event": "selection notice",
        "offset_value": 5,
        "offset_unit": "month",
        "boundary": "before",
    }

    merged = merge_extraction(
        intermediate("final_deadlines", [raw_item]),
        adapted.document_input,
    )

    item = field_item(merged, "final_deadlines")
    assert item["normalized_value"]["date_type"] == "ambiguous"
    assert "normalization_uncertain" in item["review_reasons"]


def test_unique_quote_location_is_resolved_before_mismatch_classification():
    quote = "신청 마감은 2027-03-01입니다."
    adapted = adapted_document("다른 안내 문단입니다.", quote)
    raw = intermediate(
        "final_deadlines",
        [present_date(0, quote, "2027-03-02")],
    )

    merged = merge_extraction(raw, adapted.document_input)

    item = field_item(merged, "final_deadlines")
    assert item["normalized_value"]["date_type"] == "ambiguous"
    assert item["item_status"] == "present"
    assert item["source_location"] == adapted.document_input["paragraphs"][1]["source_location"]


def test_removed_action_due_date_is_traced_as_normalization_unresolved():
    quote = "선정자는 신청서를 제출해야 합니다."
    adapted = adapted_document(quote)
    raw = intermediate("required_actions", [])
    raw["fields"]["required_actions"] = [
        {
            "item_status": "present",
            "paragraph_index": 0,
            "source_value": quote,
            "evidence_quote": quote,
            "normalized_value": {
                "action": "신청서 제출",
                "timing_relation": "unknown",
                "due_date": exact_date("2099-12-31"),
            },
            "review_reasons": [],
            "review_note": None,
        }
    ]

    merged = merge_extraction(raw, adapted.document_input)

    action = field_item(merged, "required_actions")
    trace = trace_item(merged, "required_actions")
    assert action["normalized_value"]["due_date"] is None
    assert trace["decision_code"] == "NORMALIZATION_UNRESOLVED"
    assert trace["gemini_value"]["due_date"]["start_iso"] == "2099-12-31"
    assert "확정할 수 없어" in trace["decision_note"]


@pytest.mark.parametrize("bad_intermediate", [None, [], "not-an-object"])
def test_non_object_intermediate_uses_existing_output_validation_error(bad_intermediate):
    adapted = adapted_document("일반 안내입니다.")

    with pytest.raises(OutputValidationError) as error:
        merge_extraction(bad_intermediate, adapted.document_input)
    assert error.value.reason == "INVALID_STRUCTURE"


def test_review_first_does_not_weaken_quote_grounding():
    adapted = adapted_document("신청 마감은 2027-03-01입니다.")
    raw = intermediate(
        "final_deadlines",
        [present_date(0, "원문에 없는 2027-03-01", "2027-03-01")],
    )

    with pytest.raises(OutputValidationError) as error:
        merge_extraction(raw, adapted.document_input)
    assert error.value.reason == "QUOTE_NOT_IN_SOURCE"


def test_strict_normalizer_remains_strict_while_hybrid_is_review_first():
    adapted = adapted_document("Application closes March 1, 2027.")
    quote = "Application closes March 1, 2027."
    raw = intermediate(
        "final_deadlines",
        [present_date(0, quote, "2027-03-01")],
    )

    with pytest.raises(OutputValidationError) as error:
        normalize_extraction(deepcopy(raw), adapted.document_input)
    assert error.value.reason == "UNVERIFIED_DATE_CANDIDATE"

    merged = merge_extraction(raw, adapted.document_input)
    assert field_item(merged, "final_deadlines")["item_status"] == "present"


def test_fixture_json_uses_same_parse_and_merge_functions_as_live_response_text():
    adapted = adapted_document("신청 마감은 2027-03-01입니다.")
    raw = intermediate(
        "final_deadlines",
        [present_date(0, "신청 마감은 2027-03-01입니다.", "2027-03-01")],
    )
    parsed = parse_gemini_json(json.dumps(raw, ensure_ascii=False))

    from_fixture = merge_extraction(parsed, adapted.document_input)
    from_object = merge_extraction(raw, adapted.document_input)

    assert from_fixture == from_object


def test_empty_fields_become_not_found_only_for_complete_document():
    adapted = adapted_document("날짜 정보가 없는 완전한 합성 문서입니다.")
    merged = merge_extraction(
        {"fields": {field: [] for field in FIELDS}},
        adapted.document_input,
    )

    assert all(
        items[0]["item_status"] == "not_found"
        for items in merged.result["fields"].values()
    )
    assert all(
        record["decision_code"] == "NO_EXTRACTED_VALUE"
        for record in merged.merge_trace["records"]
    )

    incomplete = deepcopy(adapted.document_input)
    incomplete["document_complete"] = False
    with pytest.raises(ValueError):
        merge_extraction(
            {"fields": {field: [] for field in FIELDS}},
            incomplete,
        )


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"timezone": None},
        {"end_iso": None},
        {"start_iso": None},
        {"precision": "date"},
        {
            "start_iso": "2027-01-15T18:00:00",
            "end_iso": "2027-01-15T18:00:00",
        },
    ],
    ids=[
        "missing_timezone",
        "missing_end",
        "missing_start",
        "wrong_precision",
        "missing_offset",
    ],
)
def test_incomplete_gemini_datetime_without_rule_candidate(
    invalid_fields,
):
    quote = "Deadline: January 15, 2027 at 18:00 KST."
    adapted = adapted_document(quote)

    assert adapted.document_input["date_candidates"] == []

    raw_item = present_date(0, quote, "2027-01-15")

    raw_item["normalized_value"] = {
        "date_type": "exact_datetime",
        "start_iso": "2027-01-15T18:00:00+09:00",
        "end_iso": "2027-01-15T18:00:00+09:00",
        "timezone": "Asia/Seoul",
        "precision": "minute",
        "conflict_values": [],
        "notes": None,
        **invalid_fields,
    }

    merged = merge_extraction(
        intermediate("final_deadlines", [raw_item]),
        adapted.document_input,
    )

    validate_extraction_result(merged.result)

    item = field_item(merged, "final_deadlines")

    assert item["item_status"] == "present"
    assert item["normalized_value"]["date_type"] == "ambiguous"
    assert item["normalized_value"]["start_iso"] is None
    assert item["normalized_value"]["end_iso"] is None
    assert "normalization_uncertain" in item["review_reasons"]
    assert item["evidence_quote"] == quote


@pytest.mark.parametrize("include_defaults", [True, False])
def test_valid_gemini_datetime_without_rule_candidate(
    include_defaults,
):
    quote = "Deadline: January 15, 2027 at 18:00 KST."
    adapted = adapted_document(quote)

    assert adapted.document_input["date_candidates"] == []

    raw_item = present_date(0, quote, "2027-01-15")

    value = {
        "date_type": "exact_datetime",
        "start_iso": "2027-01-15T18:00:00+09:00",
        "end_iso": "2027-01-15T18:00:00+09:00",
        "timezone": "Asia/Seoul",
        "precision": "minute",
    }

    if include_defaults:
        value.update({
            "conflict_values": [],
            "notes": None,
        })

    raw_item["normalized_value"] = value

    merged = merge_extraction(
        intermediate("final_deadlines", [raw_item]),
        adapted.document_input,
    )

    validate_extraction_result(merged.result)

    item = field_item(merged, "final_deadlines")
    normalized = item["normalized_value"]

    assert item["item_status"] == "present"
    assert normalized["date_type"] == "exact_datetime"
    assert normalized["start_iso"] == value["start_iso"]
    assert normalized["end_iso"] == value["end_iso"]
    assert normalized["timezone"] == "Asia/Seoul"
    assert "normalization_uncertain" in item["review_reasons"]
def _build_validation_order_test_result():
    quote = "\uc2e0\uccad \ub9c8\uac10\uc740 2027-03-01\uc785\ub2c8\ub2e4."
    adapted = adapted_document(quote)
    raw = intermediate(
        "final_deadlines",
        [present_date(0, quote, "2027-03-01")],
    )
    return merge_extraction(raw, adapted.document_input).result


@pytest.mark.parametrize("missing_field", ["fields", "item_status"])
def test_schema_validation_precedes_lint(monkeypatch, missing_field):
    from ai import gemini_extractor

    result = deepcopy(_build_validation_order_test_result())

    if missing_field == "fields":
        del result["fields"]
    else:
        del result["fields"]["final_deadlines"][0]["item_status"]

    def unexpected_lint(*args, **kwargs):
        pytest.fail("lint_answer must not run for invalid schema")

    monkeypatch.setattr(
        gemini_extractor,
        "lint_answer",
        unexpected_lint,
    )

    with pytest.raises(OutputValidationError) as exc_info:
        validate_extraction_result(result)

    assert exc_info.value.reason == "SCHEMA_MISMATCH"


def test_valid_schema_preserves_lint_failure(monkeypatch):
    from ai import gemini_extractor

    result = _build_validation_order_test_result()
    calls = []

    def failing_lint(data, *, enforce_current_contract):
        calls.append(enforce_current_contract)
        return ["synthetic semantic validation error"]

    monkeypatch.setattr(
        gemini_extractor,
        "lint_answer",
        failing_lint,
    )

    with pytest.raises(OutputValidationError) as exc_info:
        validate_extraction_result(result)

    assert exc_info.value.reason == "LINT_FAILED"
    assert calls == [True]


def test_valid_schema_and_lint_preserve_result():
    result = _build_validation_order_test_result()

    assert validate_extraction_result(result) == result

