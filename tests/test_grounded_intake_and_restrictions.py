import pytest

from ai.extraction_merger import merge_extraction
from ai.extraction_normalizer import FIELDS
from ai.date_value_utils import range_end_value
from ai.omission_detection import flag_uncovered_eligibility_restrictions
from extraction.date_rules import extract_date_candidates
from extraction.input_adapter import _verified_intake_years


def paragraphs(*texts):
    return [
        {"text": text, "input_index": index,
         "source_location": {
             "locator_type": "pdf_text", "page": 1, "section": None, "paragraph_index": None,
             "table_index": None, "cell": None, "image_region": None,
             "locator_text": None, "location_note": None,
         }}
        for index, text in enumerate(texts)
    ]


@pytest.mark.parametrize("mark", ["'", "’", "‘"])
def test_short_year_reuses_only_year_from_matching_intake_range(mark):
    document = paragraphs(
        "장학생 선발 공고",
        f"가. 공고 및 서류 접수 : {mark}26년 10월 14일(수) ~ 11월 13일(금) 18시까지(한국시간 기준)",
        "6. 접수 기간 : 2026년 10월 14일(수) 09시 ~ 11월 13일(금) 18시",
    )
    text = document[1]["text"]
    [candidate] = extract_date_candidates(
        text, timezone_name="Asia/Seoul", verified_years=_verified_intake_years(document)[1],
    )
    assert candidate.source_text.startswith(f"{mark}26년")
    assert candidate.normalized_value["start_iso"] == "2026-10-14"
    assert candidate.normalized_value["end_iso"] == "2026-11-13T18:00:00+09:00"
    assert candidate.review_reasons == ["date_incomplete"]


@pytest.mark.parametrize("reference, target", [
    ("발표 기간: 2026년 10월 14일 ~ 11월 13일", "'26년 10월 14일 ~ 11월 13일"),
    ("접수 기간: 2126년 10월 14일 ~ 11월 13일", "'25년 10월 14일 ~ 11월 13일"),
    ("접수 기간: 2026년 12월 28일 ~ 2027년 1월 4일", "'26년 12월 28일 ~ 1월 4일"),
])
def test_short_year_has_no_unrelated_or_cross_year_inference(reference, target):
    document = paragraphs("접수 기간: " + target, reference)
    assert _verified_intake_years(document) == {}
    [candidate] = extract_date_candidates(document[0]["text"], timezone_name="Asia/Seoul")
    assert candidate.review_reasons == ["date_incomplete"]


def test_short_year_rejects_conflicting_centuries():
    document = paragraphs(
        "지원사업 공고",
        "접수 기간: '26년 10월 14일 ~ 11월 13일",
        "접수 기간: 2026년 10월 14일 ~ 11월 13일",
        "접수 기간: 2126년 10월 14일 ~ 11월 13일",
    )
    assert _verified_intake_years(document) == {}


@pytest.mark.parametrize("first, second", [
    ("사업 A 안내", "사업 B 안내"),
    ("1차 모집", "2차 모집"),
    ("1. 청년 현장지원 사업", "2. 청년 주거지원 사업"),
])
def test_matching_calendar_dates_cannot_join_distinct_obligations(first, second):
    document = paragraphs(
        first, "접수 기간: '26년 10월 14일 ~ 11월 13일",
        second, "접수 기간: 2026년 10월 14일 ~ 11월 13일",
    )
    assert _verified_intake_years(document) == {}


def test_calendar_match_without_identified_scope_stays_unresolved():
    document = paragraphs(
        "접수 기간: '26년 10월 14일 ~ 11월 13일",
        "접수 기간: 2026년 10월 14일 ~ 11월 13일",
    )
    assert _verified_intake_years(document) == {}


def test_identical_restrictions_in_same_scope_surface_once():
    fields = {"eligibility_conditions": []}
    trace = flag_uncovered_eligibility_restrictions(fields, paragraphs(
        "프로그램 운영 공고", "1. 기존 참여자는 신청 불가", "5. 기존 참여자는 신청 불가",
    ))
    assert len(fields["eligibility_conditions"]) == 1
    assert fields["eligibility_conditions"][0]["evidence_quote"] == "1. 기존 참여자는 신청 불가"
    assert [(row["input_index"], row["evidence_quote"], row["source_location"]["page"]) for row in trace] == [
        (2, "5. 기존 참여자는 신청 불가", 1),
    ]


@pytest.mark.parametrize("texts", [
    ("사업 A 안내", "1. 기존 참여자는 신청 불가", "사업 B 안내", "5. 기존 참여자는 신청 불가"),
    ("1. 기존 참여자는 신청 불가 (다만 단기 과정은 신청 가능)",
     "5. 기존 참여자는 신청 불가 (다만 장기 과정은 신청 가능)"),
    ("1. 기존 참여자는 신청 불가", "5. 외부 참여자는 신청 불가"),
])
def test_distinct_restriction_scopes_or_exceptions_remain_separate(texts):
    fields = {"eligibility_conditions": []}
    flag_uncovered_eligibility_restrictions(fields, paragraphs(*texts))
    assert len(fields["eligibility_conditions"]) == 2


def test_restriction_from_distinct_source_page_is_not_dropped():
    source = paragraphs("1. 기존 참여자는 신청 불가", "5. 기존 참여자는 신청 불가")
    source[1]["source_location"]["page"] = 2
    fields = {"eligibility_conditions": []}
    assert flag_uncovered_eligibility_restrictions(fields, source) == []
    assert [item["paragraph_index"] for item in fields["eligibility_conditions"]] == [0, 1]


def test_restriction_already_extracted_at_later_occurrence_keeps_its_item():
    source = paragraphs("프로그램 운영 공고", "1. 기존 참여자는 신청 불가", "5. 기존 참여자는 신청 불가")
    extracted = {"paragraph_index": 2, "evidence_quote": source[2]["text"]}
    fields = {"eligibility_conditions": [extracted]}
    [trace] = flag_uncovered_eligibility_restrictions(fields, source)
    assert fields["eligibility_conditions"] == [extracted]
    assert trace["input_index"] == 1
    assert trace["retained_input_index"] == 2


@pytest.mark.parametrize("day, zone", [("월", "Asia/Seoul"), ("수", None)])
def test_short_year_keeps_weekday_and_timezone_checks(day, zone):
    text = f"'26년 10월 14일({day}) ~ 11월 13일(금) 18시"
    [candidate] = extract_date_candidates(text, timezone_name=zone, verified_years={0: 2026})
    assert candidate.normalized_value is None
    assert candidate.review_reasons == ["normalization_uncertain"]


def test_mixed_range_retains_incomplete_start_but_does_not_taint_verified_deadline():
    source = "접수 기간: ’26년 10월 14일(수) ~ 11월 13일(금) 18시"
    inputs = paragraphs("지원사업 공고", source, "접수 기간: 2026년 10월 14일(수) 09시 ~ 11월 13일(금) 18시")
    [candidate] = extract_date_candidates(
        source, timezone_name="Asia/Seoul", verified_years=_verified_intake_years(inputs)[1],
    )
    document = {"document_complete": True, "paragraphs": inputs, "date_candidates": [{
        "input_index": 1, "source_text": candidate.source_text,
        "source_location": inputs[1]["source_location"], "normalized_value": candidate.normalized_value,
        "review_required": True, "review_reasons": candidate.review_reasons, "review_note": candidate.note,
    }]}
    fields = {field: [] for field in FIELDS}
    raw = {"item_status": "present", "paragraph_index": 1, "source_value": source,
           "evidence_quote": source, "review_reasons": [], "review_note": None}
    fields["periods"] = [{**raw, "normalized_value": candidate.normalized_value}]
    fields["final_deadlines"] = [{**raw, "normalized_value": range_end_value(candidate.normalized_value)}]
    results = merge_extraction({"fields": fields}, document).result["fields"]
    assert results["periods"][0]["normalized_value"]["date_type"] == "ambiguous"
    assert "date_incomplete" in results["periods"][0]["review_reasons"]
    assert results["final_deadlines"][0]["normalized_value"]["end_iso"] == "2026-11-13T18:00:00+09:00"
    assert not results["final_deadlines"][0]["review_required"]


@pytest.mark.parametrize("restriction, exception", [
    ("기존 참여자는 신청 불가", "다만 단기 과정 참가자는 신청 가능"),
    ("일반 전형 재직자는 지원 제외", "다만 휴직자는 지원 가능"),
    ("동일 사업 재수혜 금지", "다만 공공 시범사업은 신청 가능"),
])
@pytest.mark.parametrize("mode", ["missing", "partial", "complete"])
def test_restriction_and_exception_are_preserved_or_flagged(restriction, exception, mode):
    text = f"{restriction} ({exception})"
    document = {"document_complete": True, "paragraphs": paragraphs(text), "date_candidates": []}
    fields = {field: [] for field in FIELDS}
    if mode != "missing":
        fields["eligibility_conditions"].append({
            "item_status": "present", "paragraph_index": 0, "source_value": restriction,
            "evidence_quote": text if mode == "complete" else restriction,
            "normalized_value": {"subject": "신청자", "attribute": "제한 사항",
                                 "comparator": "prohibited", "value": restriction,
                                 "exceptions": [exception] if mode == "complete" else []},
            "review_reasons": [], "review_note": None,
        })
    [item] = merge_extraction({"fields": fields}, document).result["fields"]["eligibility_conditions"]
    assert item["evidence_quote"] == text
    assert item["review_required"] == (mode != "complete")
    if mode == "missing":
        assert item["item_status"] == "insufficient_evidence"
        assert item["normalized_value"] is None
    if mode == "complete":
        assert item["normalized_value"]["exceptions"] == [exception]
