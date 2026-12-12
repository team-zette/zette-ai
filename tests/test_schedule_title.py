"""일정 제목의 근거, 전달, 선택 필드 호환성 회귀 테스트."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from ai.extraction_errors import OutputValidationError
from ai.extraction_merger import merge_extraction
from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.gemini_extractor import validate_extraction_result
from ai.extraction_validator import validate_grounding
from ai.result_contract import (
    build_deployed_success_envelope,
    build_success_envelope,
    validate_result_envelope,
)
from ai.schedule_title import schedule_title
from extraction.merge_policy import DateCandidatePolicy
from evaluation.pilot_scoring import rule_candidates_response


ROOT = Path(__file__).resolve().parents[1]


def _input(*texts: str) -> dict:
    return {
        "document_complete": True,
        "date_candidates": [],
        "paragraphs": [
            {"text": text, "source_location": {
                "locator_type": "pdf_text", "page": 1, "section": None,
                "paragraph_index": index, "table_index": None, "cell": None,
                "image_region": None, "locator_text": None, "location_note": None,
            }}
            for index, text in enumerate(texts)
        ],
    }


def _item(index: int, quote: str, *, period: bool = False) -> dict:
    date = "2026-01-31"
    value = {
        "date_type": "date_range" if period else "exact_date",
        "start_iso": "2026-01-01" if period else date,
        "end_iso": date,
        "precision": "date",
    }
    return {
        "item_status": "present", "paragraph_index": index,
        "source_value": quote, "evidence_quote": quote,
        "normalized_value": value, "review_reasons": [], "review_note": None,
    }


def _intermediate(**items: list[dict]) -> dict:
    return {"fields": {field: items.get(field, []) for field in FIELDS}}


def test_gemini_only_period_and_deadline_titles_reach_schema():
    period = "월세 지원 신청 기간: 2026년 1월 1일~2026년 1월 31일"
    deadline = "월세 지원 보완 서류 마감: 2026년 1월 31일"
    result = normalize_extraction(
        _intermediate(periods=[_item(0, period, period=True)],
                      final_deadlines=[_item(1, deadline)]),
        _input(period, deadline),
        date_candidate_policy=DateCandidatePolicy.MODEL_ONLY,
    )
    assert result["fields"]["periods"][0]["title"] == "월세 지원 신청 기간"
    assert result["fields"]["final_deadlines"][0]["title"] == "월세 지원 보완 서류 마감"
    validate_extraction_result(result)


def test_same_date_keeps_distinct_schedule_purposes():
    application = "장학금 신청 마감: 2026년 1월 31일"
    documents = "장학금 서류 제출 마감: 2026년 1월 31일"
    result = normalize_extraction(
        _intermediate(final_deadlines=[_item(0, application), _item(1, documents)]),
        _input(application, documents),
        date_candidate_policy=DateCandidatePolicy.MODEL_ONLY,
    )
    assert [item["title"] for item in result["fields"]["final_deadlines"]] == [
        "장학금 신청 마감", "장학금 서류 제출 마감",
    ]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("장학 사업 활동 기간: 2026년 1월 1일~1월 31일", "장학 사업 활동 기간"),
        ("신청자 활동 기간: 2026년 1월 1일~1월 31일", "신청자 활동 기간"),
    ],
)
def test_schedule_title_prefers_contextual_purpose(source, expected):
    assert schedule_title("periods", _item(0, source, period=True)) == expected


def test_schedule_title_handles_compound_purpose_without_partial_match():
    source = "장학금 보완 서류 기간: 2026년 1월 1일~1월 31일"
    assert schedule_title("periods", _item(0, source, period=True)) == "장학금 보완 서류 기간"

    source = "장학금 보완 서류 제출 마감: 2026년 1월 31일"
    assert schedule_title("final_deadlines", _item(0, source)) == "장학금 보완 서류 마감"


def test_schedule_title_does_not_duplicate_purpose_or_suffix():
    source = "장학 사업 기간: 2026년 1월 1일~1월 31일"
    assert schedule_title("periods", _item(0, source, period=True)) == "장학 사업 기간"


def test_schedule_title_keeps_fallback_for_ambiguous_purpose():
    source = "장학 프로그램 일정: 2026년 1월 1일~1월 31일"
    assert schedule_title("periods", _item(0, source, period=True)) is None


def test_date_without_purpose_has_no_fabricated_title():
    item = {"item_status": "present", "evidence_quote": "2026년 1월 31일", "source_value": "2026년 1월 31일"}
    assert schedule_title("periods", item, "2026년 1월 31일") is None
    assert schedule_title("final_deadlines", item, "2026년 1월 31일") is None
    assert schedule_title("final_deadlines", {"item_status": "not_found"}) is None
    assert schedule_title("periods", {
        "item_status": "present", "evidence_quote": "장학금 신청 마감: 2026년 1월 31일",
    }) is None


def test_grounded_section_name_can_clarify_generic_schedule():
    item = {
        "item_status": "present", "source_value": "신청 기간: 2026년 1월 1일~31일",
        "evidence_quote": "신청 기간: 2026년 1월 1일~31일",
        "source_location": {"section": "월세 지원"},
    }
    assert schedule_title("periods", item) == "월세 지원 신청 기간"


def test_grounding_rejects_invented_schedule_title():
    quote = "장학금 신청 마감: 2026년 1월 31일"
    document = _input(quote)
    document["date_candidates"] = [{
        "input_index": 0,
        "source_location": document["paragraphs"][0]["source_location"],
        "source_text": quote,
        "normalized_value": {
            "date_type": "exact_date", "start_iso": "2026-01-31",
            "end_iso": "2026-01-31", "precision": "date", "timezone": None,
            "conflict_values": [], "relative_to_event": None, "offset_value": None,
            "offset_unit": None, "boundary": None,
        },
    }]
    result = normalize_extraction(
        _intermediate(final_deadlines=[_item(0, quote)]), document,
    )
    validate_grounding(result, document)
    result["fields"]["final_deadlines"][0]["title"] = "월세 지원 신청 마감"
    with pytest.raises(OutputValidationError, match="일정 제목"):
        validate_grounding(result, document)


def test_rule_candidate_title_uses_source_paragraph():
    quote = "2026년 1월 31일까지"
    paragraph = "장학금 신청 마감: 2026년 1월 31일까지"
    source = _input(paragraph)["paragraphs"][0]["source_location"]
    candidate = {
        "input_index": 0, "source_location": source, "source_text": quote,
        "normalized_value": {"date_type": "exact_date", "start_iso": "2026-01-31",
                             "end_iso": "2026-01-31", "precision": "date"},
    }
    result = rule_candidates_response([candidate], [{"text": paragraph}])
    assert result["fields"]["final_deadlines"][0]["title"] == "장학금 신청 마감"


def test_hybrid_keeps_title_and_legacy_response_without_title_is_valid():
    quote = "장학금 신청 마감: 2026년 1월 31일"
    merged = merge_extraction(
        _intermediate(final_deadlines=[_item(0, quote)]),
        _input(quote),
    )
    assert merged.result["fields"]["final_deadlines"][0]["title"] == "장학금 신청 마감"

    old = json.loads((ROOT / "docs/examples/analysis_success.json").read_text())
    validate_result_envelope(old)
    updated = deepcopy(old)
    updated["analysis_result"]["fields"]["final_deadlines"][0]["title"] = "장학금 신청 마감"
    validate_result_envelope(updated)
    updated["analysis_result"]["fields"]["final_deadlines"][0]["title"] = None
    with pytest.raises(OutputValidationError, match="스키마"):
        validate_result_envelope(updated)


def test_final_api_envelope_retains_title():
    old = json.loads((ROOT / "docs/examples/analysis_success.json").read_text())
    fields = deepcopy(old["analysis_result"]["fields"])
    fields["final_deadlines"][0]["title"] = "장학금 신청 마감"
    envelope = build_success_envelope(
        request_context=old["request_context"], file_metadata=old["file"],
        fields=fields, document_input={"coverage": old["analysis_result"]["coverage"]},
        execution_metadata=old["execution_metadata"],
    )
    assert envelope["analysis_result"]["fields"]["final_deadlines"][0]["title"] == "장학금 신청 마감"

    deployed = build_deployed_success_envelope(
        request_context=old["request_context"], file_metadata=old["file"],
        fields=fields, execution_metadata=old["execution_metadata"],
        document_title="장학금 신청 안내",
        document_statistics={
            "page_count": 1, "table_count": 0, "paragraph_count": 2,
            "ocr_page_count": 0,
        },
    )
    assert deployed["document_title"] == "장학금 신청 안내"
    assert deployed["analysis_result"]["fields"]["final_deadlines"][0]["title"] == "장학금 신청 마감"
