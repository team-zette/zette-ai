"""문서 완전성·원문 위치 추출 입력 어댑터 회귀 테스트."""

from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from extraction import (
    ExtractionInputConfig,
    InputFailureKind,
    PreprocessingMode,
    SourceRestorationError,
    adapt_extraction_input,
    collect_verified_review_sources,
    map_input_failure,
    restore_extraction_sources,
)
from extraction import input_adapter
from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.extraction_errors import (
    ExtractionConfigError,
    ExtractionInputError,
    OutputValidationError,
)
from ai.gemini_extractor import _process_response
from ai.gemini_input import serialize_gemini_input
from ai.extraction_validator import validate_date_candidates, validate_grounding
from ai.result_contract import build_review_evidence, validate_analysis_result_semantics
from ai.schedule_context import grounded_date_sources
from ai import gemini_extractor
from preprocessing import build_common_document

ROOT = Path(__file__).resolve().parents[1]


def hwp_document(*texts: str) -> dict:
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
    return build_common_document(parsed)


def on_config(*, budget: int = 1000, **kwargs) -> ExtractionInputConfig:
    return ExtractionInputConfig(
        preprocessing_mode=PreprocessingMode.ON,
        budget=budget,
        measure=len,
        **kwargs,
    )


def test_preprocessing_on_off_share_boundary_without_mutating_input():
    document = hwp_document("가 안내\r\n", "마감일은 2027년 3월 1일입니다.")
    snapshot = deepcopy(document)

    raw = adapt_extraction_input(
        document,
        document_id="run/raw",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    processed = adapt_extraction_input(
        document,
        document_id="run/processed",
        config=on_config(),
    )

    assert raw.status == processed.status == "ready"
    assert raw.document_input["paragraphs"][0]["text"] == "가 안내\r\n"
    assert processed.document_input["paragraphs"][0]["text"] == "가 안내\n"
    for result in (raw, processed):
        assert [candidate["candidate_id"] for candidate in result.document_input["date_candidates"]] == [
            "C-001"
        ]
        assert result.document_input["date_candidates"][0]["normalized_value"]["start_iso"] == (
            "2027-03-01"
        )
    assert document == snapshot
    assert raw.trace["preprocessing_mode"] == "OFF"
    assert processed.trace["preprocessing_mode"] == "ON"
    assert processed.trace["paragraph_sources"][0]["recovery_method"] == (
        "recover_chunk+recover_source"
    )
    assert [
        paragraph["input_index"]
        for paragraph in processed.document_input["paragraphs"]
    ] == list(range(len(processed.document_input["paragraphs"])))


def test_date_candidate_ids_and_raw_ranges_are_stable_and_location_sensitive():
    document = hwp_document(
        "머리\r\n마감 2027-03-01",
        "재안내 2027-03-01",
    )
    first = adapt_extraction_input(
        document,
        document_id="run/candidate-stability",
        config=on_config(),
    )
    second = adapt_extraction_input(
        document,
        document_id="run/candidate-stability",
        config=on_config(),
    )

    assert first.status == second.status == "ready"
    assert first.document_input["date_candidates"] == second.document_input["date_candidates"]
    assert [candidate["candidate_id"] for candidate in first.document_input["date_candidates"]] == [
        "C-001",
        "C-002",
    ]
    assert [candidate["input_index"] for candidate in first.document_input["date_candidates"]] == [
        0,
        1,
    ]
    traces = first.trace["candidate_sources"]
    assert traces[0]["cleaned_range"] == {"start": 6, "end": 16}
    assert traces[0]["raw_range"] == {"start": 7, "end": 17}
    assert traces[0]["original_source_text"] == "2027-03-01"
    assert traces[0]["source_refs"] != traces[1]["source_refs"]


def test_parenthesized_zone_and_relative_business_day_preserve_unsupported_parts():
    result = adapt_extraction_input(
        hwp_document(
            "마감 2026-05-31 18:30 (Europe/London)",
            "1차 합격일로부터 3영업일 이내",
        ),
        document_id="run/date-boundaries",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )

    assert result.status == "ready"
    foreign, relative = result.document_input["date_candidates"]
    assert foreign["source_text"] == "2026-05-31 18:30 (Europe/London)"
    assert foreign["normalized_value"] is None
    assert foreign["review_reasons"] == ["normalization_uncertain"]
    assert "Asia/Seoul" not in json.dumps(foreign, ensure_ascii=False)
    assert relative["normalized_value"] == {
        "date_type": "relative_deadline",
        "start_iso": None,
        "end_iso": None,
        "timezone": None,
        "precision": "unknown",
        "conflict_values": [],
        "notes": None,
        "relative_to_event": "1차 합격일",
        "offset_value": 3,
        "offset_unit": "business_day",
        "boundary": "within",
    }


def test_cross_paragraph_period_is_not_auto_joined_and_keeps_review_signal():
    result = adapt_extraction_input(
        hwp_document(
            "신청 기간은 2027년 3월 1일부터",
            "2027년 3월 10일까지입니다.",
        ),
        document_id="run/cross-paragraph-period",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )

    candidates = result.document_input["date_candidates"]
    assert [candidate["normalized_value"]["date_type"] for candidate in candidates] == [
        "open_ended",
        "open_ended",
    ]
    assert all(
        "normalization_uncertain" in candidate["review_reasons"]
        and "자동 연결하지 않습니다" in candidate["review_note"]
        for candidate in candidates
    )
    assert not any(
        candidate["normalized_value"]["date_type"] == "date_range"
        for candidate in candidates
    )


@pytest.mark.parametrize(
    "texts",
    [
        ("효력은 2027-03-01부터",),
        ("제출은 2027-03-10까지",),
        ("기준일 2027-03-01", "제출은 2027-03-10까지"),
    ],
)
def test_unpaired_open_periods_are_not_marked_as_cross_paragraph(texts):
    result = adapt_extraction_input(
        hwp_document(*texts),
        document_id="run/unpaired-period",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )

    assert result.status == "ready"
    assert all(
        "normalization_uncertain" not in candidate["review_reasons"]
        and (
            candidate["review_note"] is None
            or "문단 경계를 넘는 기간" not in candidate["review_note"]
        )
        for candidate in result.document_input["date_candidates"]
    )


def test_candidate_input_alias_cannot_bypass_original_location_grounding():
    first_location = {"paragraph_index": 0, "section": "원문 A"}
    second_location = {"paragraph_index": 1, "section": "원문 B"}
    value = {
        "date_type": "exact_date",
        "start_iso": "2027-03-01",
        "end_iso": "2027-03-01",
        "timezone": None,
        "precision": "date",
        "conflict_values": [],
        "notes": None,
    }
    document_input = {
        "document_complete": True,
        "paragraphs": [
            {
                "input_index": 0,
                "text": "마감 2027-03-01",
                "source_location": first_location,
            },
            {
                "input_index": 1,
                "text": "마감 2027-03-01",
                "source_location": second_location,
            },
        ],
        "date_candidates": [
            {
                "candidate_id": "C-001",
                "input_index": 0,
                "input_indices": [1],
                "source_text": "2027-03-01",
                "source_location": first_location,
                "normalized_value": value,
            }
        ],
    }
    result = {
        "fields": {
            "periods": [
                {
                    "item_id": "periods-1",
                    "evidence_quote": "2027-03-01",
                    "source_location": second_location,
                    "normalized_value": value,
                }
            ]
        }
    }

    with pytest.raises(OutputValidationError) as error:
        validate_date_candidates(result, document_input)
    assert error.value.reason == "DATE_CANDIDATE_MISMATCH"


def test_repeated_context_date_candidate_is_deduplicated_by_raw_identity():
    document = hwp_document("2027-03-01", "첫째. 둘째.")
    document["order_status"] = "reported"
    document["elements"][0].update(kind="heading", heading_level=1)
    result = adapt_extraction_input(
        document,
        document_id="run/context-date-dedup",
        config=on_config(
            budget=15,
            annotations={
                "element_1": {
                    "basis": "합성 문장의 검수된 경계",
                    "sentence_boundaries": [4],
                    "protected_ranges": [],
                }
            },
            contexts={
                "element_1": {
                    "basis": "확인한 적용 제목",
                    "element_ids": ["element_0"],
                }
            },
        ),
    )

    assert result.status == "ready"
    occurrences = [
        paragraph
        for paragraph in result.document_input["paragraphs"]
        if "2027-03-01" in paragraph["text"]
    ]
    assert len(occurrences) >= 2
    assert [candidate["candidate_id"] for candidate in result.document_input["date_candidates"]] == [
        "C-001"
    ]
    assert len(result.document_input["date_candidates"][0]["input_indices"]) == len(occurrences)
    assert len(result.trace["candidate_sources"][0]["input_occurrences"]) == len(occurrences)
    assert len(result.trace["candidate_sources"]) == 1
    sources = grounded_date_sources(
        result.document_input["paragraphs"],
        result.document_input["date_candidates"],
    )
    assert [index for index, _ in sources["2027-03-01"]] == (
        result.document_input["date_candidates"][0]["input_indices"]
    )


def test_deferred_range_is_incomplete_and_forbids_not_found():
    document = hwp_document("신청한다. 다만 조건.")
    result = adapt_extraction_input(
        document,
        document_id="run/deferred",
        config=on_config(budget=3),
    )

    assert result.status == "failure"
    assert result.document_input["document_complete"] is False
    assert result.trace["not_found_allowed"] is False
    assert any(reason.startswith("deferred:") for reason in result.trace["incompleteness_reasons"])
    assert result.failure["category"] == "internal"
    assert result.failure["failed_stage"] == "preprocessing"
    with pytest.raises(ExtractionInputError, match="완전하고 일치하는") as error:
        gemini_extractor.extract_information_with_metadata(
            result,
            "합성 시스템 지침",
        )
    assert error.value.reason == "INCOMPLETE_DOCUMENT"


def test_mapping_loss_fails_closed_in_both_modes():
    document = hwp_document("원문")
    document["elements"][0]["source_spans"] = []

    raw = adapt_extraction_input(
        document,
        document_id="run/raw-loss",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    processed = adapt_extraction_input(
        document,
        document_id="run/processed-loss",
        config=on_config(),
    )

    for result in (raw, processed):
        assert result.status == "failure"
        assert result.document_input["document_complete"] is False
        assert result.trace["not_found_allowed"] is False
        assert "mapping_unavailable" in result.trace["incompleteness_reasons"]


def test_unknown_detailed_location_uses_document_scope_with_review():
    document = hwp_document("직접 근거")
    position = document["elements"][0]["source_spans"][0]["position"]
    position.update(section=None, paragraph_index=None, note="세부 위치 미확보")
    result = adapt_extraction_input(
        document,
        document_id="run/unknown-location",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )

    assert result.status == "ready"
    location = result.document_input["paragraphs"][0]["source_location"]
    assert location["locator_type"] == "document_scope"
    trace = result.trace["paragraph_sources"][0]
    assert trace["review_required"] is True
    assert trace["review_reasons"] == ["other"]


def test_multiple_parts_require_one_common_location_and_never_use_first_only():
    document = hwp_document("앞뒤")
    element = document["elements"][0]
    first = element["source_spans"][0]
    first["text_range"] = {"start": 0, "end": 1}
    second = deepcopy(first)
    second["text_range"] = {"start": 1, "end": 2}
    element["source_spans"].append(second)

    common = adapt_extraction_input(
        document,
        document_id="run/common-location",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    assert common.status == "ready"
    assert common.trace["paragraph_sources"][0]["source_part_count"] == 2
    assert "2개 source part" in common.document_input["paragraphs"][0][
        "source_location"
    ]["location_note"]

    different = deepcopy(document)
    different["elements"][0]["source_spans"][1]["position"]["paragraph_index"] = 1
    section_level = adapt_extraction_input(
        different,
        document_id="run/different-locations",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    assert section_level.status == "ready"
    section_location = section_level.document_input["paragraphs"][0]["source_location"]
    assert section_location["locator_type"] == "hwp_section"
    assert section_location["section"] == "Section0"
    assert section_location["paragraph_index"] is None
    assert "paragraph_index" in section_location["location_note"]

    no_common_location = deepcopy(different)
    no_common_location["elements"][0]["source_spans"][1]["position"]["section"] = (
        "Section1"
    )
    rejected_processed = adapt_extraction_input(
        no_common_location,
        document_id="run/different-locations-processed",
        config=on_config(),
    )
    assert rejected_processed.status == "failure"
    assert rejected_processed.document_input["paragraphs"] == []
    assert "multiple_source_locations" in rejected_processed.trace[
        "incompleteness_reasons"
    ]


def test_pdf_parts_with_different_regions_use_common_page_location():
    document = {
        "document_structure_version": "0.1.0",
        "file_type": "pdf",
        "order_status": "reported",
        "surfaces": [
            {
                "surface_id": "surface_0",
                "kind": "page",
                "page": 1,
                "width": 600,
                "height": 800,
                "unit": "point",
            }
        ],
        "elements": [
            {
                "element_id": "element_0",
                "source_ref": "pages[0].blocks[0]",
                "parent_id": None,
                "kind": "paragraph",
                "text": "앞뒤",
                "heading_level": None,
                "grid": None,
                "source_spans": [
                    {
                        "text_range": {"start": 0, "end": 1},
                        "extraction_method": "text",
                        "position": {
                            "surface_id": "surface_0",
                            "page": 1,
                            "section": None,
                            "paragraph_index": None,
                            "table_index": None,
                            "cell": None,
                            "region": {"x": 10, "y": 10, "width": 20, "height": 10},
                            "note": None,
                        },
                    },
                    {
                        "text_range": {"start": 1, "end": 2},
                        "extraction_method": "text",
                        "position": {
                            "surface_id": "surface_0",
                            "page": 1,
                            "section": None,
                            "paragraph_index": None,
                            "table_index": None,
                            "cell": None,
                            "region": {"x": 40, "y": 10, "width": 20, "height": 10},
                            "note": None,
                        },
                    },
                ],
            }
        ],
    }
    result = adapt_extraction_input(
        document,
        document_id="run/pdf-common-page",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    assert result.status == "ready"
    location = result.document_input["paragraphs"][0]["source_location"]
    assert location["locator_type"] == "pdf_text"
    assert location["page"] == 1
    assert location["image_region"] is None
    assert "region" in location["location_note"]


def test_ocr_warnings_are_only_linked_or_unlinked_internal_trace():
    parsed = {
        "status": "success",
        "file_type": "pdf",
        "pages": [
            {
                "page": 1,
                "coordinate_system": {
                    "width": 600,
                    "height": 800,
                    "unit": "point",
                    "space": "unrotated_page",
                },
                "blocks": [
                    {
                        "text": "마감일 2027",
                        "bbox": [40, 40, 180, 60],
                        "source": "native",
                    }
                ],
                "ocr_warnings": [
                    {
                        "type": "NUMERIC_CONFLICT",
                        "source_refs": ["pages[0].blocks[0]"],
                        "native_text": "마감일 2027",
                        "ocr_text": "마감일 2028",
                    },
                    {
                        "type": "PARTIAL_OCR_FAILURE",
                        "source_refs": ["pages[9]"],
                    },
                ],
            }
        ],
    }
    result = adapt_extraction_input(
        build_common_document(parsed),
        document_id="run/ocr-warning",
        config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
            partial_coverage_contract_enabled=True,
        ),
    )

    warnings = result.trace["ocr_warnings"]
    assert [warning["link_status"] for warning in warnings] == ["linked", "unlinked"]
    assert warnings[0]["paragraph_indices"] == [0]
    assert warnings[1]["paragraph_indices"] == []
    assert "native_text" not in warnings[0] and "ocr_text" not in warnings[0]
    assert "ocr_warnings" not in result.document_input


def test_partial_ocr_is_fail_closed_until_coverage_contract_is_enabled():
    parsed = {
        "status": "success",
        "file_type": "pdf",
        "pages": [{
            "page": 1,
            "coordinate_system": {
                "width": 600, "height": 800, "unit": "point",
                "space": "unrotated_page",
            },
            "blocks": [{
                "text": "기존 텍스트", "bbox": [40, 40, 180, 60], "source": "native",
            }],
            "ocr_warnings": [{"type": "PARTIAL_OCR_FAILURE"}],
        }],
    }
    document = build_common_document(parsed)
    failed = adapt_extraction_input(
        document,
        document_id="run/partial-gate-default",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    assert failed.status == "failure"
    assert failed.failure == map_input_failure(InputFailureKind.OCR)
    assert failed.trace["incompleteness_reasons"] == ["partial_ocr_contract_not_enabled"]

    enabled = adapt_extraction_input(
        document,
        document_id="run/partial-gate-enabled",
        config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
            partial_coverage_contract_enabled=True,
        ),
    )
    assert enabled.status == "ready"
    assert enabled.document_input["coverage"]["status"] == "partial"
    assert enabled.trace["not_found_allowed"] is False

    normalized = normalize_extraction(
        {"fields": {field: [] for field in FIELDS}},
        enabled.document_input,
    )
    validate_grounding(normalized, enabled.document_input)
    restored = restore_extraction_sources(normalized, enabled)
    item = restored["fields"]["eligibility_conditions"][0]
    assert item["item_status"] == "unverified"
    assert item["evidence_quote"] is None


def test_alternate_image_ocr_cannot_override_primary_numeric_evidence():
    text = "평점 3.5 이상"
    parsed = {"status": "success", "file_type": "image", "result": {
        "coordinate_system": {"width": 500, "height": 300, "unit": "pixel", "space": "original_image"},
        "blocks": [{"text": text, "bbox": [10, 10, 150, 35]}],
        "ocr_warnings": [{"type": "NUMERIC_CONFLICT", "source_refs": ["result.blocks[0]"],
                          "native_text": text, "ocr_text": "평점 3.9 이상"}],
    }}
    adapted = adapt_extraction_input(
        build_common_document(parsed), document_id="image-conflict", config=on_config(),
    )
    assert adapted.trace["ocr_warnings"][0]["verified_source_count"] == 1
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["eligibility_conditions"] = [{
        "item_status": "present", "paragraph_index": 0, "source_value": text, "evidence_quote": text,
        "normalized_value": {"subject": "신청자", "attribute": "평점", "comparator": "at_least", "value": "3.5"},
        "review_reasons": [], "review_note": None,
    }]
    [item] = restore_extraction_sources(
        normalize_extraction(intermediate, adapted.document_input), adapted,
    )["fields"]["eligibility_conditions"]
    assert item["evidence_quote"] == text
    assert item["normalized_value"] is None
    assert item["review_required"]
    assert "evidence_insufficient" in item["review_reasons"]


def test_numeric_conflict_preserves_two_restorable_sources_without_preference():
    parsed = {
        "status": "success",
        "file_type": "pdf",
        "pages": [{
            "page": 1,
            "coordinate_system": {
                "width": 600, "height": 800, "unit": "point",
                "space": "unrotated_page",
            },
            "blocks": [
                {"text": "연령은 19세 이상", "bbox": [40, 40, 180, 60], "source": "native"},
                {"text": "연령은 18세 이상", "bbox": [40, 80, 180, 100], "source": "ocr"},
            ],
            "ocr_warnings": [{
                "type": "NUMERIC_CONFLICT",
                "source_refs": ["pages[0].blocks[0]", "pages[0].blocks[1]"],
                "native_text": "연령은 19세 이상",
                "ocr_text": "연령은 18세 이상",
            }],
        }],
    }
    adapted = adapt_extraction_input(
        build_common_document(parsed),
        document_id="run/numeric-conflict",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    assert adapted.trace["ocr_warnings"][0]["verified_source_count"] == 2
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["eligibility_conditions"] = [{
        "item_status": "present", "paragraph_index": 0,
        "source_value": "19세 이상", "evidence_quote": "연령은 19세 이상",
        "normalized_value": {
            "subject": "신청자", "attribute": "연령", "comparator": "at_least",
            "value": "19", "unit": "세", "condition": None, "exceptions": [],
        },
        "review_reasons": [], "review_note": None,
    }]
    restored = restore_extraction_sources(
        normalize_extraction(intermediate, adapted.document_input), adapted,
    )
    item = restored["fields"]["eligibility_conditions"][0]
    assert item["item_status"] == "present"
    assert "conflicting_source" in item["review_reasons"]
    review_sources = collect_verified_review_sources(restored, adapted)
    sources = review_sources[item["item_id"]]
    assert {source["evidence_quote"] for source in sources} == {"연령은 18세 이상"}
    coverage = {
        key: deepcopy(value)
        for key, value in adapted.document_input["coverage"].items()
        if key != "warning_links"
    }
    review_evidence = build_review_evidence(
        restored["fields"], coverage, review_sources=review_sources,
    )
    assert not validate_analysis_result_semantics({
        "fields": restored["fields"],
        "coverage": coverage,
        "review_evidence": review_evidence,
    })


@pytest.mark.parametrize(
    ("upstream", "category", "code", "stage"),
    [
        ({"status": "failure", "error": {"code": "PARSING_FAILED"}}, "parsing", "PARSING_FAILED", "parsing"),
        ({"status": "failure", "error": {"code": "OCR_FAILED"}}, "ocr", "OCR_FAILED", "ocr"),
        (
            {"status": "failure", "error": {"code": "EXECUTION_TIMEOUT"}},
            "timeout",
            "EXECUTION_TIMEOUT",
            "preprocessing",
        ),
        (
            {"status": "failure", "error": {"code": "FILE_NOT_FOUND"}},
            "input_validation",
            "INPUT_VALIDATION_FAILED",
            "input_validation",
        ),
    ],
)
def test_upstream_failure_mapping(upstream, category, code, stage):
    result = adapt_extraction_input(
        upstream,
        document_id="run/failure",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    assert result.failure["category"] == category
    assert result.failure["code"] == code
    assert result.failure["failed_stage"] == stage
    assert result.document_input["document_complete"] is False


def test_timeout_maps_to_existing_failure_contract():
    result = adapt_extraction_input(
        hwp_document("원문"),
        document_id="run/timeout",
        config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
            deadline_exceeded=True,
        ),
    )
    assert result.failure == map_input_failure(InputFailureKind.TIMEOUT)
    assert result.failure["category"] == "timeout"
    assert result.failure["failed_stage"] == "preprocessing"


def test_timeout_has_priority_over_upstream_stage_failure():
    result = adapt_extraction_input(
        {"status": "failure", "error": {"code": "OCR_FAILED"}},
        document_id="run/timeout-priority",
        config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
            deadline_exceeded=True,
        ),
    )
    assert result.failure["category"] == "timeout"
    assert result.failure["code"] == "EXECUTION_TIMEOUT"


def test_all_failure_descriptors_match_existing_error_schema():
    schema = json.loads(
        (ROOT / "docs" / "schemas" / "analysis_failure.schema.json").read_text()
    )
    validator = Draft202012Validator(
        {"$ref": "#/$defs/error", "$defs": schema["$defs"]}
    )
    for kind in InputFailureKind:
        assert not list(validator.iter_errors(map_input_failure(kind))), kind


def test_ready_locations_match_existing_success_location_schema():
    answer_schema = json.loads(
        (ROOT / "evaluation" / "schemas" / "answer_key.schema.json").read_text()
    )
    validator = Draft202012Validator(
        {"$ref": "#/$defs/source_location", "$defs": answer_schema["$defs"]}
    )
    document = hwp_document("직접 근거")
    detailed = adapt_extraction_input(
        document,
        document_id="run/location-schema",
        config=on_config(),
    )
    unknown = deepcopy(document)
    position = unknown["elements"][0]["source_spans"][0]["position"]
    position.update(section=None, paragraph_index=None)
    scope = adapt_extraction_input(
        unknown,
        document_id="run/scope-schema",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    for result in (detailed, scope):
        for paragraph in result.document_input["paragraphs"]:
            assert not list(validator.iter_errors(paragraph["source_location"]))


@pytest.mark.parametrize("mode", [PreprocessingMode.OFF, PreprocessingMode.ON])
def test_empty_common_document_is_parsing_failure(mode):
    config = (
        on_config()
        if mode == PreprocessingMode.ON
        else ExtractionInputConfig(preprocessing_mode=mode)
    )
    document = hwp_document(" ")
    result = adapt_extraction_input(
        document,
        document_id=f"run/empty-{mode.value.lower()}",
        config=config,
    )
    assert result.failure["category"] == "parsing"
    assert result.failure["failed_stage"] == "parsing"
    assert result.document_input["document_complete"] is False


@pytest.mark.parametrize(
    ("original", "model_quote", "mode"),
    [
        ("Café 학생", "Cafe\u0301 학생", PreprocessingMode.ON),
        ("Cafe\u0301 학생", "Café 학생", PreprocessingMode.OFF),
        ("가 학생", "가 학생", PreprocessingMode.OFF),
        ("가 학생", "가 학생", PreprocessingMode.ON),
        ("가\r\n\u3000학생", "가 학생", PreprocessingMode.ON),
    ],
)
def test_canonical_quote_recovers_original_in_service_path(original, model_quote, mode):
    parsed = {
        "status": "success",
        "file_type": "hwp",
        "result": {"blocks": [{"text": original, "location": "Section0/paragraph_3"}]},
    }
    adapted = adapt_extraction_input(
        build_common_document(parsed), document_id="canonical-quote",
        config=ExtractionInputConfig(preprocessing_mode=mode, budget=100_000, measure=len),
    )
    raw = {"fields": {field: [] for field in FIELDS}}
    raw["fields"]["eligibility_conditions"] = [{
        "item_status": "present",
        "paragraph_index": 0,
        "evidence_quote": model_quote,
        "source_value": model_quote,
        "normalized_value": {
            "subject": "신청자", "attribute": "안내", "comparator": "other", "value": "학생",
        },
        "review_reasons": [],
        "review_note": None,
    }]
    result = _process_response(
        SimpleNamespace(text=json.dumps(raw, ensure_ascii=False)),
        adapted.document_input, "canonical-quote", source_adapter=adapted, hybrid=True,
    )
    item = result.result["fields"]["eligibility_conditions"][0]
    assert item["evidence_quote"] == original
    assert item["source_value"] == original
    assert item["source_location"]["section"] == "Section0"
    assert item["source_location"]["paragraph_index"] == 2


def test_normalizer_input_index_and_original_quote_restoration_roundtrip():
    parsed = {
        "status": "success",
        "file_type": "hwp",
        "result": {
            "blocks": [
                {"text": "가 안내\r\n", "location": "Section0/paragraph_3"}
            ]
        },
    }
    adapted = adapt_extraction_input(
        build_common_document(parsed),
        document_id="run/normalizer-roundtrip",
        config=on_config(),
    )
    paragraph = adapted.document_input["paragraphs"][0]
    assert paragraph["input_index"] == 0
    assert paragraph["source_location"]["paragraph_index"] == 2
    assert paragraph["text"] == "가 안내\n"

    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["eligibility_conditions"] = [
        {
            "item_status": "present",
            "paragraph_index": 0,
            "evidence_quote": "가 안내",
            "source_value": "가 안내",
            "normalized_value": {
                "subject": "신청자",
                "attribute": "안내",
                "comparator": "other",
                "value": "가 안내",
            },
            "review_reasons": [],
            "review_note": None,
        }
    ]
    normalized = normalize_extraction(intermediate, adapted.document_input)
    validate_grounding(normalized, adapted.document_input)
    restored = restore_extraction_sources(normalized, adapted)
    item = restored["fields"]["eligibility_conditions"][0]
    assert item["evidence_quote"] == "가 안내"
    assert item["source_value"] == "가 안내"
    assert item["source_location"]["section"] == "Section0"
    assert item["source_location"]["paragraph_index"] == 2

    invalid = deepcopy(normalized)
    invalid["fields"]["eligibility_conditions"][0]["evidence_quote"] = "없는 인용"
    with pytest.raises(SourceRestorationError):
        restore_extraction_sources(invalid, adapted)

    response = type(
        "SyntheticResponse",
        (),
        {"text": json.dumps(intermediate, ensure_ascii=False)},
    )()
    processed = gemini_extractor._process_response(
        response,
        adapted.document_input,
        "adapter-roundtrip",
        source_adapter=adapted,
    )
    processed_item = processed["fields"]["eligibility_conditions"][0]
    assert processed_item["evidence_quote"] == "가 안내"
    assert processed_item["source_location"]["paragraph_index"] == 2
    assert issubclass(SourceRestorationError, OutputValidationError)

    with pytest.raises(OutputValidationError) as missing_context:
        gemini_extractor._process_response(
            response,
            adapted.document_input,
            "adapter-roundtrip-without-context",
        )
    assert missing_context.value.reason == "SOURCE_RESTORATION_REQUIRED"

    with pytest.raises(ExtractionInputError) as detached_input:
        gemini_extractor.extract_information_with_metadata(
            adapted.document_input,
            "합성 시스템 지침",
        )
    assert detached_input.value.reason == "SOURCE_RESTORATION_REQUIRED"

@pytest.mark.parametrize("mode", [None, "invalid"])
def test_legacy_gemini_input_ignores_invalid_mode(monkeypatch, mode):
    monkeypatch.setenv("ZETTE_GEMINI_INPUT_MODE", "invalid")
    document = {"text": "기존 입력 경로 테스트"}

    result = serialize_gemini_input(
        document, adapted=False, mode=mode,
    )

    assert result == json.dumps(document, ensure_ascii=False)


@pytest.mark.parametrize("mode", [None, "invalid"])
def test_adapted_gemini_input_rejects_invalid_mode(monkeypatch, mode):
    monkeypatch.setenv("ZETTE_GEMINI_INPUT_MODE", "invalid")
    adapted = adapt_extraction_input(
        hwp_document("첫 번째 문단", "접수 마감 2027년 3월 1일"),
        document_id="invalid-mode", config=on_config(),
    )

    with pytest.raises(ExtractionConfigError) as error:
        serialize_gemini_input(
            adapted.document_input, adapted=True, mode=mode,
        )
    assert error.value.reason == "INVALID_INPUT_MODE"

def test_compact_gemini_input_preserves_text_candidates_and_coverage():
    adapted = adapt_extraction_input(
        hwp_document("첫 번째 문단", "접수 마감 2027년 3월 1일"),
        document_id="compact", config=on_config(),
    )
    original = deepcopy(adapted.document_input)
    compact = json.loads(serialize_gemini_input(adapted.document_input, adapted=True, mode="compact"))
    full = json.loads(serialize_gemini_input(adapted.document_input, adapted=True, mode="full"))
    assert full == original == adapted.document_input
    assert compact["coverage"] == full["coverage"]
    assert compact["document_complete"] is full["document_complete"]
    assert [p["text"] for p in compact["paragraphs"]] == [p["text"] for p in full["paragraphs"]]
    assert [p["input_index"] for p in compact["paragraphs"]] == [0, 1]
    assert compact["paragraphs"][0]["source_location"] == {"section": "Section0"}
    assert compact["date_candidates"]
    assert compact["date_candidates"] == [
        {k: v for k, v in c.items() if k != "source_location"} for c in full["date_candidates"]
    ]


@pytest.mark.parametrize("corruption", [
    "duplicate_paragraph", "missing_paragraph", "duplicate_candidate",
    "wrong_candidate_index", "missing_alias", "duplicate_alias",
])
def test_gemini_input_rejects_invalid_references(corruption):
    adapted = adapt_extraction_input(
        hwp_document("첫 번째 문단", "접수 마감 2027년 3월 1일"),
        document_id="invalid-reference", config=on_config(),
    )
    document = adapted.document_input
    first, second = document["paragraphs"]
    candidate = document["date_candidates"][0]
    if corruption == "duplicate_paragraph":
        second["input_index"] = first["input_index"]
    elif corruption == "missing_paragraph":
        del second["input_index"]
    elif corruption == "duplicate_candidate":
        document["date_candidates"].append(deepcopy(candidate))
    elif corruption == "wrong_candidate_index":
        candidate["input_index"] = 8
    elif corruption == "missing_alias":
        candidate["input_indices"] = [0]
    else:
        candidate["input_indices"] *= 2
    with pytest.raises(ExtractionInputError, match="참조"):
        serialize_gemini_input(document, adapted=True, mode="compact")


@pytest.mark.parametrize("mode,reference,duplicate,reason", [
    ("full", 1, False, None),
    ("compact", 1, False, None),
    ("compact", 99, False, "INVALID_PARAGRAPH_INDEX"),
    ("compact", 0, True, "QUOTE_NOT_IN_SOURCE"),
])
def test_gemini_input_fixed_response_restores_or_rejects(monkeypatch, mode, reference, duplicate, reason):
    text = "가 안내"
    adapted = adapt_extraction_input(
        hwp_document("근거 없음", text, text if duplicate else "다른 문단"),
        document_id="compact-fixed-response", config=on_config(),
    )
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["eligibility_conditions"] = [{
        "item_status": "present", "paragraph_index": reference, "evidence_quote": "가 안내",
        "source_value": "가 안내",
        "normalized_value": {"subject": "신청자", "attribute": "안내", "comparator": "other", "value": "가 안내"},
        "review_reasons": [], "review_note": None,
    }]
    calls = []

    def generate_content(**kwargs):
        calls.append(json.loads(kwargs["contents"]))
        return SimpleNamespace(text=json.dumps(intermediate), usage_metadata=None)

    monkeypatch.setenv("GEMINI_API_KEY", "fake-local-key")
    monkeypatch.setenv("ZETTE_GEMINI_INPUT_MODE", mode)
    monkeypatch.setattr(gemini_extractor, "_make_client",
                        lambda *_: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    if reason:
        with pytest.raises(OutputValidationError) as exc:
            gemini_extractor.extract_information_with_metadata(adapted, "합성 시스템 지침", hybrid=True)
        assert exc.value.reason == reason
    else:
        merged, _ = gemini_extractor.extract_information_with_metadata(adapted, "합성 시스템 지침", hybrid=True)
        item = merged.result["fields"]["eligibility_conditions"][0]
        assert item["evidence_quote"] == text
        assert item["source_location"]["paragraph_index"] == 1
        assert item["source_location"]["section"] == "Section0"
    [sent] = calls
    assert ("paragraph_index" in sent["paragraphs"][1]["source_location"]) == (mode == "full")


def test_document_scope_is_accepted_with_adapter_input_index():
    document = hwp_document("직접 근거")
    position = document["elements"][0]["source_spans"][0]["position"]
    position.update(section=None, paragraph_index=None)
    adapted = adapt_extraction_input(
        document,
        document_id="run/document-scope-normalizer",
        config=on_config(),
    )
    intermediate = {"fields": {field: [] for field in FIELDS}}
    intermediate["fields"]["eligibility_conditions"] = [
        {
            "item_status": "present",
            "paragraph_index": 0,
            "evidence_quote": "직접 근거",
            "source_value": "직접 근거",
            "normalized_value": {
                "subject": "신청자",
                "attribute": "조건",
                "comparator": "other",
                "value": "직접 근거",
            },
            "review_reasons": [],
            "review_note": None,
        }
    ]
    normalized = normalize_extraction(intermediate, adapted.document_input)
    validate_grounding(normalized, adapted.document_input)
    restored = restore_extraction_sources(normalized, adapted)
    item = restored["fields"]["eligibility_conditions"][0]
    assert item["source_location"]["locator_type"] == "document_scope"
    assert item["review_required"] is True
    assert item["review_reasons"] == ["other"]


def test_restore_repeated_source_value_uses_unique_occurrence_in_verified_quote():
    adapted = adapt_extraction_input(
        hwp_document("3월 15일까지 제출 / 3월 15일 이후 접수 불가"),
        document_id="run/repeated-source-value",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    paragraph = adapted.document_input["paragraphs"][0]
    result = {"fields": {field: [] for field in FIELDS}}
    result["fields"]["eligibility_conditions"] = [{
        "item_status": "present",
        "evidence_quote": "3월 15일까지 제출",
        "source_value": "3월 15일까지",
        "source_location": paragraph["source_location"],
        "review_reasons": [],
        "review_note": None,
    }]

    restored = restore_extraction_sources(result, adapted)
    item = restored["fields"]["eligibility_conditions"][0]
    assert item["source_value"] == "3월 15일까지"
    assert item["evidence_quote"] == "3월 15일까지 제출"
    assert item["source_location"] == paragraph["source_location"]


def test_restore_rejects_duplicate_value_inside_verified_quote():
    adapted = adapt_extraction_input(
        hwp_document("3월 15일과 3월 15일을 모두 확인하세요"),
        document_id="run/ambiguous-source-value",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    paragraph = adapted.document_input["paragraphs"][0]
    result = {"fields": {field: [] for field in FIELDS}}
    result["fields"]["eligibility_conditions"] = [{
        "item_status": "present",
        "evidence_quote": paragraph["text"],
        "source_value": "3월 15일",
        "source_location": paragraph["source_location"],
        "review_reasons": [],
        "review_note": None,
    }]

    with pytest.raises(SourceRestorationError):
        restore_extraction_sources(result, adapted)


def test_restore_rejects_duplicate_quote_with_ambiguous_original_position():
    adapted = adapt_extraction_input(
        hwp_document("중복 인용. 중복 인용."),
        document_id="run/ambiguous-quote-position",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    paragraph = adapted.document_input["paragraphs"][0]
    result = {"fields": {field: [] for field in FIELDS}}
    result["fields"]["eligibility_conditions"] = [{
        "item_status": "present",
        "evidence_quote": "중복 인용.",
        "source_value": "인용",
        "source_location": paragraph["source_location"],
        "review_reasons": [],
        "review_note": None,
    }]

    with pytest.raises(SourceRestorationError):
        restore_extraction_sources(result, adapted)
    result["fields"]["eligibility_conditions"][0]["item_id"] = "EL-001"

    with pytest.raises(SourceRestorationError) as error:
        restore_extraction_sources(
            result,
            adapted,
            source_trace={"EL-001": 0},
        )
    diagnostic = error.value.diagnostic
    assert diagnostic.field == "eligibility_conditions"
    assert diagnostic.item_index == 0
    assert diagnostic.input_paragraph_index == 0
    assert diagnostic.quote_length == len("중복 인용.")
    assert diagnostic.paragraph_length == len(paragraph["text"])
    assert diagnostic.candidate_count == 2
    assert diagnostic.restoration_reason == "ambiguous_quote_location"


def test_restore_pdf_multisource_quote_with_value_in_single_source_part():
    text = "마감은 2027-03-15입니다. 제출은 온라인으로 하세요."
    split = text.index(" 제출은")
    position = lambda paragraph_index: {
        "surface_id": "surface_0",
        "page": 1,
        "section": None,
        "paragraph_index": paragraph_index,
        "table_index": None,
        "cell": None,
        "region": {"x": paragraph_index * 50, "y": 10, "width": 40, "height": 10},
        "note": None,
    }
    document = {
        "document_structure_version": "0.1.0",
        "file_type": "pdf",
        "order_status": "reported",
        "surfaces": [{
            "surface_id": "surface_0", "kind": "page", "page": 1,
            "width": 600, "height": 800, "unit": "point",
        }],
        "elements": [{
            "element_id": "element_0",
            "source_ref": "pages[0].blocks[0]",
            "parent_id": None,
            "kind": "paragraph",
            "text": text,
            "heading_level": None,
            "grid": None,
            "source_spans": [
                {
                    "text_range": {"start": 0, "end": split},
                    "extraction_method": "text",
                    "position": position(0),
                },
                {
                    "text_range": {"start": split, "end": len(text)},
                    "extraction_method": "text",
                    "position": position(1),
                },
            ],
        }],
    }
    adapted = adapt_extraction_input(
        document,
        document_id="run/pdf-multi-source-value",
        config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    assert adapted.status == "ready"
    paragraph = adapted.document_input["paragraphs"][0]
    value_start = paragraph["text"].index("2027-03-15")
    value_recovery = input_adapter._recover_input_selection(
        adapted, 0, value_start, value_start + len("2027-03-15")
    )
    assert paragraph["source_location"]["paragraph_index"] is None
    assert value_recovery["source_location"]["paragraph_index"] == 0
    result = {"fields": {field: [] for field in FIELDS}}
    result["fields"]["eligibility_conditions"] = [{
        "item_status": "present",
        "evidence_quote": paragraph["text"],
        "source_value": "2027-03-15",
        "source_location": paragraph["source_location"],
        "review_reasons": [],
        "review_note": None,
    }]

    restored = restore_extraction_sources(result, adapted)
    item = restored["fields"]["eligibility_conditions"][0]
    assert item["evidence_quote"] == text
    assert item["source_value"] == "2027-03-15"
    assert item["source_location"]["locator_type"] == "pdf_text"
    assert item["source_location"]["paragraph_index"] is None


@pytest.mark.parametrize(
    "config",
    [
        ExtractionInputConfig(preprocessing_mode=PreprocessingMode.ON),
        ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.ON,
            budget=100,
            measure=None,
        ),
    ],
)
def test_preprocessing_on_requires_budget_and_measure(config):
    with pytest.raises(ValueError):
        adapt_extraction_input(hwp_document("원문"), document_id="run/config", config=config)
