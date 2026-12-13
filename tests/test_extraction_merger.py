"""규칙 후보와 Gemini 중간값의 결정론적 review-first 결합 테스트."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from ai.extraction_errors import OutputValidationError
from ai.extraction_merger import merge_extraction
from ai.extraction_normalizer import (
    FIELDS,
    _resolve_action_deadlines,
    _complete_documents_from_actions,
    _normalize_value,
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
from parser.document_parser import parse_document


@pytest.mark.parametrize(("source", "expected"), [
    (">=", "at_least"),
    ("greater_than_or_equal", "at_least"),
    ("gte", "at_least"),
    ("<=", "at_most"),
    ("less_than_or_equal", "at_most"),
    ("less_or_equal", "at_most"),
])
def test_comparator_aliases_normalize_only_equal_boundaries(source, expected):
    value = _normalize_value(
        "eligibility_conditions",
        {"subject": "신청자", "attribute": "평점", "comparator": source, "value": "3"},
        "합성 자격 조건",
        "평점 3점 이상",
    )

    assert value["comparator"] == expected


def test_strict_comparator_is_not_coerced_to_inclusive_boundary():
    value = _normalize_value(
        "eligibility_conditions",
        {"subject": "신청자", "attribute": "평점", "comparator": "<", "value": "3"},
        "합성 자격 조건",
        "평점 3점 미만",
    )

    assert value["comparator"] == "<"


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


@pytest.mark.parametrize("boundary, second_form, should_link", [
    ((), (), True),
    (("□ 추가 모집",), (), False),
    ((), ("② 예비 참여 신청서",), False),
    ((), ("② 별도 선발 지원서",), False),
])
def test_submission_alias_requires_unique_form_in_same_intake(boundary, second_form, should_link):
    name = "사업 참여 신청서"
    signing = "※ 본인 및 보호자의 서명 후 사진 파일로 신청서에 첨부하거나 서명된 원본의 스캔본을 제출하세요."
    submit = "2. 신청서 작성 후 담당자 이메일로 제출"
    filename = '- 제출 시, 파일명은 "[이름] 사업 참여"'
    texts = ("□ 신청방법", "1. 사업 참여 신청서 일체 작성", f"① {name}",
             *second_form, signing, *boundary, submit, filename)
    adapted = adapted_document(*texts)
    form = {"item_status": "present", "paragraph_index": 2, "source_value": name,
            "evidence_quote": texts[2], "normalized_value": {"name": name, "requiredness": "required",
                                                            "accepted_formats": ["hwp", "pdf"]}}
    action = {"item_status": "present", "paragraph_index": texts.index(submit), "source_value": submit,
              "evidence_quote": submit, "normalized_value": {"action": "신청서 제출", "mandatory": True,
                                                            "timing_relation": "unknown"}}
    intermediate = {"fields": {**{field: [] for field in FIELDS},
                               "required_documents": [form], "required_actions": [action]}}
    merged = merge_extraction(intermediate, adapted.document_input)
    fields = merged.result["fields"]
    assert len(fields["required_documents"]) == (1 if should_link else 2)
    value = fields["required_documents"][0]["normalized_value"]
    assert value["accepted_formats"] == ["hwp", "pdf"]
    assert fields["required_actions"][0]["normalized_value"]["action"] == "신청서 작성 후 제출"
    if should_link:
        assert value["condition"] == f"{signing}\n{filename}"
        assert fields["required_actions"][1]["normalized_value"]["action"] == "본인 및 보호자의 서명"
        assert fields["required_actions"][1]["evidence_quote"] == signing
        assert len(merged.merge_trace["document_qualifier_sources"]) == 2
    else:
        assert value["condition"] is None
        assert len(fields["required_actions"]) == 1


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


def test_labeled_ocr_ranges_keep_roles_and_original_evidence():
    apply = "지원 접수 12 월 1 일 (월) ~ 12 월 15 일 (화)"
    activity = "활동 기간: 2027 년 1 월 1 일 ~ 12 월 31 일"
    event = "결과 발표 2026 년 12 월 21 일"
    doc = adapted_document(apply, activity, activity, event).document_input

    def uncertain(index, quote):
        return {
            **present_date(index, quote, "2026-12-15"),
            "item_status": "insufficient_evidence",
            "normalized_value": None,
            "review_reasons": ["evidence_insufficient", "normalization_uncertain"],
            "review_note": "날짜 확인 필요",
        }

    raw = intermediate("final_deadlines", [
        uncertain(0, apply), uncertain(1, activity), uncertain(1, activity), uncertain(2, activity),
        present_date(3, event, "2026-12-21"),
    ])
    result = merge_extraction(raw, doc).result["fields"]
    assert result["final_deadlines"][0]["item_status"] == "not_found"
    periods = result["periods"]
    assert [entry["evidence_quote"] for entry in periods] == [apply, activity, activity]
    assert periods[0]["normalized_value"] is None
    assert all(entry["normalized_value"]["end_iso"] == "2027-12-31" for entry in periods[1:])


def test_labeled_schedule_cannot_bypass_grounding():
    doc = adapted_document("결과 발표 2026년 12월 21일").document_input
    item = present_date(0, "결과 발표 2026년 12월 25일", "2026-12-25")
    with pytest.raises(OutputValidationError, match="고유하게 확인"):
        merge_extraction(intermediate("final_deadlines", [item]), doc)


def test_verified_application_end_can_remain_a_deadline_but_activity_end_cannot():
    apply = "신청 기간: 2026 년 12 월 1 일 ~ 12 월 15 일"
    activity = "교육 기간: 2026 년 12 월 1 일 ~ 12 월 15 일"
    doc = adapted_document(apply, activity).document_input
    raw = intermediate("final_deadlines", [
        present_date(0, apply, "2026-12-15"), present_date(1, activity, "2026-12-15"),
    ])
    result = merge_extraction(raw, doc).result["fields"]
    assert [item["evidence_quote"] for item in result["final_deadlines"]] == [apply]
    assert [item["evidence_quote"] for item in result["periods"]] == [activity]


def due_action(index, quote, due_date, action="지원 접수"):
    return {
        **present_date(index, quote, "2026-12-15"),
        "normalized_value": {
            "action": action, "actor": "신청자", "mandatory": True,
            "due_date": due_date, "timing_relation": "unknown",
            "dependency_item_ids": ["DL-999"],
        },
    }


@pytest.mark.parametrize("quote", [
    "지원 접수 12 월 1 일 (화) ~ 12 월 15 일 (화)",
    "지원 접수 2026 년 12 월 1 일 (월) ~ 12 월 15 일 (화)",
])
def test_reclassified_application_range_keeps_action_without_inventing_a_due_date(quote):
    doc = adapted_document(quote).document_input
    candidate, = doc["date_candidates"]
    if candidate["normalized_value"] is None:
        assert "요일" in candidate["review_note"]
        due_date = {
            **exact_date("2026-12-15"), "date_type": "ambiguous",
            "start_iso": None, "end_iso": None, "precision": "unknown",
        }
    else:
        due_date = candidate["normalized_value"]
    deadline = {
        **present_date(0, quote, "2026-12-15"),
        "item_status": "insufficient_evidence", "normalized_value": None,
        "review_reasons": ["evidence_insufficient", "date_incomplete"], "review_note": "원래 검토 사유",
    }
    raw = intermediate("final_deadlines", [deadline])
    action = due_action(0, quote, due_date)
    action.update(review_reasons=["date_incomplete"], review_note="원래 검토 사유")
    raw["fields"]["required_actions"] = [action]
    fields = merge_extraction(raw, doc).result["fields"]
    kept, = fields["required_actions"]
    assert fields["final_deadlines"][0]["item_status"] == "not_found"
    assert fields["periods"][0]["evidence_quote"] == quote
    assert kept["item_status"] == "present" and kept["evidence_quote"] == quote
    assert kept["normalized_value"]["due_date"] is None
    assert kept["normalized_value"]["dependency_item_ids"] == []
    assert kept["review_required"] and "date_incomplete" in kept["review_reasons"]
    assert "원래 검토 사유" in kept["review_note"]


def test_linked_unresolved_deadline_does_not_override_action_and_is_kept_for_review():
    quote = "서류 제출 마감: 2026년 12월 15일"
    doc = adapted_document(quote).document_input
    raw = intermediate("final_deadlines", [{
        **present_date(0, quote, "2026-12-15"),
        "item_status": "insufficient_evidence", "normalized_value": None,
        "review_reasons": ["evidence_insufficient"], "review_note": "마감 확인",
    }])
    raw["fields"]["required_actions"] = [due_action(0, quote, exact_date("2026-12-15"), "서류 제출")]
    action, = merge_extraction(raw, doc).result["fields"]["required_actions"]
    assert action["item_status"] == "present" and action["review_required"]
    assert action["normalized_value"]["due_date"] is None
    assert action["normalized_value"]["dependency_item_ids"] == []


def test_duplicate_deadlines_get_one_id_shared_by_multiple_actions():
    quote = "신청 마감: 2026년 12월 15일"
    value = exact_date("2026-12-15")
    deadline = present_date(0, quote, "2026-12-15")
    raw = intermediate("final_deadlines", [deadline, deepcopy(deadline)])
    raw["fields"]["required_actions"] = [
        due_action(0, quote, value, "신청서 작성"), due_action(0, quote, value, "지원 접수"),
    ]
    fields = merge_extraction(raw, adapted_document(quote).document_input).result["fields"]
    assert [item["item_id"] for item in fields["final_deadlines"]] == ["DL-001"]
    assert len(fields["required_actions"]) == 2
    for item in fields["required_actions"]:
        normalized = item["normalized_value"]
        assert normalized["dependency_item_ids"] == ["DL-001"]
        assert normalized["due_date"]["end_iso"] == "2026-12-15"


def test_reclassification_preserves_verified_endpoint_for_same_obligation():
    quote = "신청 기간: 2026년 12월 1일 ~ 12월 15일"
    doc = adapted_document(quote).document_input
    period, = doc["date_candidates"]
    value = exact_date("2026-12-15")
    deadline = present_date(0, quote, "2026-12-15")
    whole_range = {**deadline, "normalized_value": period["normalized_value"]}
    raw = intermediate("final_deadlines", [whole_range, deadline])
    raw["fields"]["required_actions"] = [due_action(0, quote, value)]
    fields = merge_extraction(raw, doc).result["fields"]
    assert [item["item_id"] for item in fields["final_deadlines"]] == ["DL-001"]
    action, = fields["required_actions"]
    assert action["normalized_value"]["dependency_item_ids"] == ["DL-001"]
    assert action["normalized_value"]["due_date"]["end_iso"] == "2026-12-15"


@pytest.mark.parametrize(("due_kind", "deadline_specs", "expected_ids", "decision"), [
    ("exact", (), [], "NO_LINKABLE_DEADLINE"),
    ("ambiguous", (), [], "DATE_UNRESOLVED"),
    ("none", (), [], "NO_DUE_DATE"),
    ("exact", ("match",), ["DL-001"], "VERIFIED_DUE_DATE_RETAINED"),
    ("range", ("match",), ["DL-001"], "VERIFIED_DEADLINE_LINKED"),
    ("range", ("different",), [], "DIFFERENT_OBLIGATION"),
    ("range", ("mismatch",), [], "DATE_MISMATCH"),
    ("exact", ("different",), [], "DIFFERENT_OBLIGATION"),
    ("exact", ("mismatch",), [], "DATE_MISMATCH"),
    ("exact", ("unresolved",), [], "DATE_UNRESOLVED"),
    ("exact", ("mismatch", "match"), ["DL-002"], "VERIFIED_DUE_DATE_RETAINED"),
    ("exact", ("different", "match"), ["DL-002"], "VERIFIED_DUE_DATE_RETAINED"),
    ("exact", ("unresolved", "different"), [], "DATE_UNRESOLVED"),
    ("ambiguous", ("match",), [], "DATE_UNRESOLVED"),
    ("none", ("match",), ["DL-001"], "VERIFIED_DEADLINE_LINKED"),
    ("none", ("unresolved",), [], "DATE_UNRESOLVED"),
])
def test_final_action_deadline_combinations_are_idempotent(due_kind, deadline_specs, expected_ids, decision, caplog):
    quote = "신청서 제출 마감: 2026년 12월 15일"
    different = "추천서 제출 마감: 2026년 12월 15일"
    paragraphs = adapted_document(quote, different).document_input["paragraphs"]
    fields = {field: [] for field in FIELDS}
    trace = {"ACT-001": 0}
    due = exact_date("2026-12-15") if due_kind != "none" else None
    if due_kind == "range":
        due.update(date_type="date_range", start_iso="2026-12-01")
    if due_kind == "ambiguous":
        due.update(date_type="ambiguous", start_iso=None, end_iso=None, precision="unknown")
    for i, spec in enumerate(deadline_specs, 1):
        item_id = f"DL-{i:03d}"
        text = different if spec == "different" else quote
        fields["final_deadlines"].append({
            "item_id": item_id, "item_status": "insufficient_evidence" if spec == "unresolved" else "present",
            "source_value": text, "evidence_quote": text,
            "source_location": paragraphs[int(spec == "different")]["source_location"],
            "normalized_value": None if spec == "unresolved" else exact_date(
                "2026-12-16" if spec == "mismatch" else "2026-12-15"
            ),
        })
        trace[item_id] = int(spec == "different")
    fields["required_actions"] = [{
        "item_id": "ACT-001", "item_status": "present", "evidence_quote": quote, "source_value": quote,
        "source_location": paragraphs[0]["source_location"],
        "normalized_value": {"action": "신청서 제출", "due_date": due, "dependency_item_ids": ["DL-999"]},
        "review_required": False, "review_reasons": [], "review_note": None,
    }]
    result = {"fields": fields}
    with caplog.at_level("INFO", logger="uvicorn.error"):
        _resolve_action_deadlines(result, paragraphs, trace)
    action, = fields["required_actions"]
    assert action["normalized_value"]["dependency_item_ids"] == expected_ids
    expected_due = due if expected_ids else None
    if due_kind == "range" and expected_ids:
        expected_due = exact_date("2026-12-15")
    assert action["normalized_value"]["due_date"] == expected_due
    assert action["evidence_quote"] == quote
    assert decision in caplog.text and quote not in caplog.text
    snapshot = deepcopy(result)
    _resolve_action_deadlines(result, paragraphs, trace)
    assert result == snapshot
    validate_cross_field_consistency(result)


def test_ambiguous_application_action_can_exist_without_a_deadline():
    quote = "지원 접수 12 월 1 일 (화) ~ 12 월 15 일 (화)"
    doc = adapted_document(quote).document_input
    date, = doc["date_candidates"]
    raw = intermediate("required_actions", [due_action(0, quote, date["normalized_value"])])
    fields = merge_extraction(raw, doc).result["fields"]
    action, = fields["required_actions"]
    assert action["item_status"] == "present" and action["review_required"]
    assert action["normalized_value"]["due_date"] is None
    assert action["normalized_value"]["dependency_item_ids"] == []
    assert fields["final_deadlines"][0]["item_status"] == "not_found"


def trace_item(merged, field_name: str, number: int = 0) -> dict:
    item_id = field_item(merged, field_name, number)["item_id"]
    return next(
        record
        for record in merged.merge_trace["records"]
        if record["field_name"] == field_name and record["item_id"] == item_id
    )


def _grounded_item(index, quote, **value):
    if "action" in value:
        value.setdefault("timing_relation", "unknown")
    return {
        "item_status": "present", "paragraph_index": index,
        "source_value": quote, "evidence_quote": quote,
        "normalized_value": value, "review_reasons": [], "review_note": None,
    }


@pytest.mark.parametrize("quote,attribute,value,review", [
    ("aH 3.5 Olat", "학점", "3.5", True),
    pytest.param("aH 3.5 Olat", "성적", "3.5", True, id="job-2025"),
    ("평 균 평 점 3.5/4.5 이 상", "평균 평점", "3.5", False),
    ("≥ 3.5", "GPA", "3.5", False),
    ("3.5 이하", "학점", "3.5", True),
    pytest.param("성적 90점 이상", "성적", "90", False, id="supported-grade"),
    ("90", "백분율", "90", False),
])
def test_image_gpa_threshold_needs_comparison_evidence(quote, attribute, value, review):
    source = {"status": "success", "file_type": "image", "result": {
        "coordinate_system": {"width": 1191, "height": 1984, "unit": "pixel", "space": "original_image"},
        "blocks": [{"text": quote, "bbox": [895, 1318, 1072, 1342]}],
    }}
    adapted = adapt_extraction_input(build_common_document(source), document_id="image-gpa",
                                  config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF))
    normalized = dict(subject="학생", attribute=attribute, comparator="at_least", value=value,
                      unit=None, condition=None, exceptions=[])
    raw = _grounded_item(0, quote, **normalized)
    merged = merge_extraction(intermediate("eligibility_conditions", [raw]), adapted.document_input)
    restored = restore_extraction_sources(merged.result, adapted, source_trace=merged.source_trace)
    [item] = restored["fields"]["eligibility_conditions"]
    assert item["evidence_quote"] == item["source_value"] == quote
    assert item["item_status"] == "present"
    assert item["normalized_value"] == normalized
    assert item["source_location"]["locator_type"] == "image_region"
    assert item["source_location"]["image_region"] == {
        "x": 895, "y": 1318, "width": 177, "height": 24, "unit": "pixel",
    }
    assert item["review_required"] is review
    assert item["review_reasons"] == (["normalization_uncertain"] if review else [])


def _step3_notice(filename):
    path = Path(__file__).resolve().parents[1] / "samples" / filename
    return adapt_extraction_input(build_common_document(parse_document(str(path))),
                                  document_id="step3-offline", config=ExtractionInputConfig(budget=100_000, measure=len))


def test_step3_docx_generic_submission_does_not_duplicate_specific_form():
    adapted = _step3_notice("test.docx")
    doc = adapted.document_input
    def index_of(text):
        return next(i for i, p in enumerate(doc["paragraphs"]) if text in p["text"])

    form = "고속도로 장학금 신청서"
    action = "신청서 제출"
    payload = intermediate("required_documents", [_grounded_item(index_of(form), form, name=form, requiredness="required")])
    payload["fields"]["required_actions"] = [_grounded_item(index_of("4. 신청서 제출"), action, action=action, mandatory=True)]
    merged = merge_extraction(payload, doc)
    restored = restore_extraction_sources(merged.result, adapted, source_trace=merged.source_trace)
    assert [item["normalized_value"]["name"] for item in restored["fields"]["required_documents"]] == [form]
    assert restored["fields"]["required_actions"][0]["evidence_quote"] == action
    assert restored["fields"]["required_actions"][0]["normalized_value"]["due_date"] is None


def test_step3_hwp_explicit_steps_use_original_quotations_and_no_dates():
    adapted = _step3_notice("test_notice.hwp")
    doc = adapted.document_input
    online = "3. 신청방법: 재단 홈페이지 온라인 신청"
    index = next(i for i, p in enumerate(doc["paragraphs"]) if p["text"] == online)
    payload = intermediate("required_actions", [_grounded_item(index, online, action="온라인 신청", mandatory=True)])
    merged = merge_extraction(payload, doc)
    restored = restore_extraction_sources(merged.result, adapted, source_trace=merged.source_trace)
    actions = restored["fields"]["required_actions"]
    assert [item["item_status"] for item in restored["fields"]["required_documents"]] == ["not_found"]
    assert [item["normalized_value"]["action"] for item in actions] == [
        "온라인 신청", "온라인 신청서 작성", "신청인 동의", "필수 제출서류(PDF, 스캔본 등) 업로드", "최종 제출",
    ]
    for item in actions[1:]:
        assert item["normalized_value"]["due_date"] is None
        assert item["normalized_value"]["action"] == item["evidence_quote"]
        assert item["source_location"]["section"] == "Section0"
        assert item["source_location"]["paragraph_index"] is not None
    payload["fields"]["required_actions"].append(_grounded_item(
        merged.source_trace[actions[1]["item_id"]], "온라인 신청서 작성", action="신청서 작성", mandatory=True,
    ))
    assert len(merge_extraction(payload, doc).result["fields"]["required_actions"]) == 5


def test_document_dedup_preserves_different_obligations():
    quote = "재학증명서"
    doc = adapted_document(quote, f"다른 모집 유형: {quote}").document_input
    required = _grounded_item(0, quote, name=quote, requiredness="required")
    result = merge_extraction(intermediate("required_documents", [
        required, deepcopy(required),
        _grounded_item(0, quote, name=quote, requiredness="optional"),
        _grounded_item(0, quote, name=quote, requiredness="conditional", condition="해당자"),
        _grounded_item(1, quote, name=quote, requiredness="required"),
    ]), doc)
    assert [item["normalized_value"]["requiredness"] for item in result.result["fields"]["required_documents"]] == [
        "required", "optional", "conditional", "required",
    ]


def test_step3_docx_same_family_form_keeps_distinct_alternative_groups():
    doc = _step3_notice("test.docx").document_input
    entries = []
    for number, (condition, alternative) in enumerate([
        ("사망", "제적등본"), ("장애", "주민등록등본"),
    ], 1):
        index = next(i for i, p in enumerate(doc["paragraphs"])
                     if f"({condition}) 가족관계증명서 또는 {alternative}" in p["text"])
        group = f"ALT-{number}"
        for option, name in enumerate(["가족관계증명서", alternative], 1):
            bundle = f"{group}-B{option}"
            entries.append(_grounded_item(index, name, name=name, requiredness="conditional",
                condition=condition, alternative_group_id=group, alternative_bundle_id=bundle,
                alternative_clause_id=f"{bundle}-C1", alternative_set_operator="any_of",
                bundle_operator="all_of", clause_operator="all_of"))
    result = merge_extraction(intermediate("required_documents", [*entries, deepcopy(entries[0])]), doc)
    kept = [item["normalized_value"] for item in result.result["fields"]["required_documents"]]
    assert [(item["condition"], item["name"]) for item in kept] == [
        ("사망", "가족관계증명서"), ("사망", "제적등본"),
        ("장애", "가족관계증명서"), ("장애", "주민등록등본"),
    ]


@pytest.mark.parametrize("filename,quote,start,end,expected_review", [
    ("test_notice.hwp", "2026. 8. 3.(월) 10:00~8. 10.(월) 15:00 까지",
     "2026-08-03T10:00:00+09:00", "2026-08-10T15:00:00+09:00", False),
    ("test.docx", "2026.9.14(월) ～ 10.11(금)", "2026-09-14", "2026-10-11", True),
])
def test_real_notice_date_range_and_deadline(filename, quote, start, end, expected_review):
    root = Path(__file__).resolve().parents[1]
    adapted = adapt_extraction_input(
        build_common_document(parse_document(str(root / "samples" / filename))),
        document_id="offline-date-regression",
        config=ExtractionInputConfig(budget=100_000, measure=len),
    )
    doc = adapted.document_input
    index, = [p["input_index"] for p in doc["paragraphs"] if quote in p["text"]]
    period = present_date(index, quote, start)
    point = present_date(index, quote, end)
    period["normalized_value"].update(date_type="date_range", end_iso=end)
    if "T" in end:
        for item in (period, point):
            item["normalized_value"].update(precision="minute", timezone="Asia/Seoul")
        point["normalized_value"]["date_type"] = "exact_datetime"
    payload = intermediate("periods", [period])
    payload["fields"]["final_deadlines"] = [point]
    merged = merge_extraction(payload, doc)
    restored = restore_extraction_sources(merged.result, adapted, source_trace=merged.source_trace)
    for field in ("periods", "final_deadlines"):
        item, = restored["fields"][field]
        assert item["evidence_quote"] == quote
        assert item["source_location"]["paragraph_index"] is not None
        assert item["review_required"] is expected_review
        assert item["normalized_value"]["end_iso"] == (None if expected_review else end)
        if expected_review:
            assert "날짜와 요일 불일치" in item["review_note"]
            assert item["normalized_value"]["timezone"] is None
    deadline, = restored["fields"]["final_deadlines"]
    if expected_review:
        assert "소인분까지" in deadline["normalized_value"]["notes"]
    else:
        assert deadline["normalized_value"]["start_iso"] == end


def test_range_end_does_not_select_between_competing_ranges():
    text = "접수 2026.8.3~8.10., 추가 접수 2026.8.11~8.12."
    doc = adapted_document(text).document_input
    result = merge_extraction(intermediate("final_deadlines", [
        present_date(0, text, "2026-08-10"),
    ]), doc)
    item = field_item(result, "final_deadlines")
    assert item["normalized_value"]["end_iso"] is None
    assert item["review_required"]


def test_date_only_postmark_does_not_attach_to_other_obligation():
    mail = "우편 접수 2026.8.3~8.10. ※ 마감일 우편 소인까지 유효"
    online = "온라인 접수 2026.8.3~8.11."
    doc = adapted_document(mail, online).document_input
    result = merge_extraction(intermediate("final_deadlines", [
        present_date(0, mail, "2026-08-10"),
        present_date(1, online, "2026-08-11"),
    ]), doc)
    first, second = result.result["fields"]["final_deadlines"]
    assert first["normalized_value"]["notes"] == "마감일 우편 소인까지 유효"
    assert first["normalized_value"]["end_iso"] == "2026-08-10"
    assert second["normalized_value"]["notes"] is None
    assert second["normalized_value"]["end_iso"] == "2026-08-11"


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
    output["fields"].setdefault("required_documents", [])
    _resolve_action_deadlines(output, paragraphs)
    assert action["normalized_value"]["dependency_item_ids"] == ["DL-001", "DL-002"]
    assert action["normalized_value"]["due_date"] == first_conflict
    settled = deepcopy(output)
    _resolve_action_deadlines(output, paragraphs)
    assert output == settled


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


@pytest.mark.parametrize(
    ("text", "quote", "candidate_count"),
    [
        ("신청 마감 2027-03-01, 신청 마감 2027-03-01", "신청마감 2027-03-01", 2),
        ("신청 마감 2027-03-01, 신청 마감 2027-03-01", "신청 마감 2027-03-01", 2),
        ("신청 마감 2027-03-01", "신청 마감 2027-03-07", 0),
        ("신청 마감 2027-03-01", "제출 불가", 0),
    ],
)
def test_quote_recovery_rejects_ambiguous_and_changed_evidence(text, quote, candidate_count):
    adapted = adapted_document(text)
    raw = intermediate("final_deadlines", [present_date(0, quote, "2027-03-01")])
    with pytest.raises(OutputValidationError) as error:
        merge_extraction(raw, adapted.document_input)
    assert error.value.reason == "QUOTE_NOT_IN_SOURCE"
    assert error.value.diagnostic.candidate_count == candidate_count
    assert error.value.diagnostic.field == "final_deadlines"


def test_duplicate_canonical_quotes_in_different_paragraphs_are_ambiguous():
    from ai.text_utils import resolve_evidence_quote

    match = resolve_evidence_quote(
        [{"text": "가 학생"}, {"text": "가 학생"}], 0, "가학생",
    )
    assert match.quote is None
    assert match.candidate_count == 2
    assert match.normalization_applied is True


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
    if missing_field == "item_status":
        assert exc_info.value.diagnostic.field == "final_deadlines"
        assert exc_info.value.diagnostic.item_index == 0
        assert exc_info.value.diagnostic.schema_rule == "required"
        assert gemini_extractor._can_regenerate(exc_info.value)
    else:
        assert not gemini_extractor._can_regenerate(exc_info.value)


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


def test_lint_diagnostic_uses_rule_id_and_item_position():
    result = _build_validation_order_test_result()
    item = result["fields"]["final_deadlines"][0]
    result["fields"]["final_deadlines"].append({**item, "source_value": "synthetic duplicate"})

    with pytest.raises(OutputValidationError) as failure:
        validate_extraction_result(result)

    assert failure.value.reason == "LINT_FAILED"
    diagnostic = failure.value.diagnostic
    assert (diagnostic.lint_rule_id, diagnostic.field, diagnostic.item_index) == (
        "DUPLICATE_ITEM_ID", "final_deadlines", 1,
    )


@pytest.mark.parametrize("same_obligation", [True, False])
def test_verified_range_action_keeps_deadline_dependency(same_obligation):
    quote = "신청 기간: 2026년 12월 1일 ~ 12월 15일"
    other = "추천서 제출 마감: 2026년 12월 15일"

    doc = adapted_document(quote, other).document_input
    period = next(
        candidate["normalized_value"]
        for candidate in doc["date_candidates"]
        if candidate["normalized_value"]
        and candidate["normalized_value"]["date_type"] == "date_range"
    )

    deadline = present_date(
        0 if same_obligation else 1,
        quote if same_obligation else other,
        "2026-12-15",
    )

    raw = intermediate("final_deadlines", [deadline])
    raw["fields"]["required_actions"] = [
        due_action(0, quote, deepcopy(period))
    ]

    result = merge_extraction(raw, doc).result
    action, = result["fields"]["required_actions"]
    value = action["normalized_value"]

    if same_obligation:
        assert value["dependency_item_ids"] == ["DL-001"]
        assert value["due_date"] is not None
        assert value["due_date"]["end_iso"] == "2026-12-15"
    else:
        assert value["dependency_item_ids"] == []
        assert value["due_date"] is None
        assert action["review_required"]

    validate_cross_field_consistency(result)
