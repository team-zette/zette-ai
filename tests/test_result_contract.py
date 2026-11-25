"""결과 계약의 coverage·review_evidence·OCR 경계 회귀 테스트."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from ai.contract_schema_loader import ContractSchemaError, envelope_schema_path, load_envelope_schema
from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.result_contract import (
    build_failure_envelope,
    build_review_evidence,
    build_success_envelope,
    validate_analysis_result_semantics,
)


ROOT = Path(__file__).resolve().parents[1]


def test_contract_versions_select_separate_current_and_legacy_schema_files():
    assert envelope_schema_path("0.1.1", "1.0.0", "success") == (
        ROOT / "docs" / "schemas" / "legacy" / "analysis_success-0.1.1.schema.json"
    )
    assert envelope_schema_path("0.2.0", "1.1.0", "success") == (
        ROOT / "docs" / "schemas" / "analysis_success.schema.json"
    )
    assert load_envelope_schema("0.1.1", "1.0.0", "failure")["properties"][
        "contract_schema_version"
    ]["const"] == "0.1.1"
    assert load_envelope_schema("0.2.0", "1.1.0", "failure")["properties"][
        "contract_schema_version"
    ]["const"] == "0.2.0"
    with pytest.raises(ContractSchemaError, match="지원하지 않는"):
        envelope_schema_path("0.1.1", "1.1.0", "success")


def _location(page: int | None = 1) -> dict:
    return {
        "locator_type": "pdf_text" if page is not None else "document_scope",
        "page": page,
        "section": None,
        "paragraph_index": 0 if page is not None else None,
        "table_index": None,
        "cell": None,
        "image_region": None,
        "locator_text": None,
        "location_note": "합성 원문" if page is not None else "분석 범위가 불완전함",
    }


def _document(*, coverage: dict | None = None) -> dict:
    return {
        "document_complete": True,
        "paragraphs": [{"text": "신청자는 19세 이상이어야 합니다.", "source_location": _location()}],
        "date_candidates": [],
        "coverage": coverage or {"status": "complete", "issues": [], "warning_links": []},
    }


def _empty_intermediate() -> dict:
    return {"fields": {field: [] for field in FIELDS}}


def test_complete_document_uses_unreviewed_not_found():
    result = normalize_extraction(_empty_intermediate(), _document())
    item = result["fields"]["eligibility_conditions"][0]
    assert item["item_status"] == "not_found"
    assert item["review_required"] is False
    assert item["review_reasons"] == []
    assert item["review_note"] is None


def test_partial_coverage_uses_unverified_without_fabricated_evidence():
    coverage = {
        "status": "partial",
        "issues": [{"reason": "partial_ocr_failure", "source_location": _location()}],
        "warning_links": [],
    }
    result = normalize_extraction(_empty_intermediate(), _document(coverage=coverage))
    item = result["fields"]["eligibility_conditions"][0]
    assert item["item_status"] == "unverified"
    assert item["source_value"] is None
    assert item["normalized_value"] is None
    assert item["evidence_quote"] is None
    assert item["source_location"]["locator_type"] == "document_scope"
    assert item["review_reasons"] == ["incomplete_coverage"]


def test_linked_numeric_conflict_keeps_grounded_value_and_marks_review():
    intermediate = _empty_intermediate()
    intermediate["fields"]["eligibility_conditions"] = [{
        "item_status": "present",
        "paragraph_index": 0,
        "source_value": "19세 이상",
        "evidence_quote": "신청자는 19세 이상이어야 합니다.",
        "normalized_value": {
            "subject": "신청자", "attribute": "연령", "comparator": "at_least",
            "value": "19", "unit": "세", "condition": None, "exceptions": [],
        },
        "review_reasons": [],
        "review_note": None,
    }]
    document = _document(coverage={
        "status": "complete",
        "issues": [],
        "warning_links": [{
            "warning_type": "NUMERIC_CONFLICT",
            "paragraph_indices": [0],
            "link_status": "linked",
            "verified_source_count": 2,
        }],
    })
    result = normalize_extraction(intermediate, document)
    item = result["fields"]["eligibility_conditions"][0]
    assert item["item_status"] == "present"
    assert item["normalized_value"]["value"] == "19"
    assert item["review_required"] is True
    assert "conflicting_source" in item["review_reasons"]


def test_unverified_numeric_conflict_becomes_insufficient_evidence_without_two_sources():
    intermediate = _empty_intermediate()
    intermediate["fields"]["eligibility_conditions"] = [{
        "item_status": "present",
        "paragraph_index": 0,
        "source_value": "19세 이상",
        "evidence_quote": "신청자는 19세 이상이어야 합니다.",
        "normalized_value": {
            "subject": "신청자", "attribute": "연령", "comparator": "at_least",
            "value": "19", "unit": "세", "condition": None, "exceptions": [],
        },
        "review_reasons": [],
        "review_note": None,
    }]
    document = _document(coverage={
        "status": "complete",
        "issues": [],
        "warning_links": [{
            "warning_type": "NUMERIC_CONFLICT",
            "paragraph_indices": [0],
            "link_status": "linked",
            "verified_source_count": 1,
        }],
    })
    item = normalize_extraction(intermediate, document)["fields"]["eligibility_conditions"][0]
    assert item["item_status"] == "insufficient_evidence"
    assert item["normalized_value"] is None
    assert "evidence_insufficient" in item["review_reasons"]
    assert "conflicting_source" not in item["review_reasons"]


def test_review_evidence_requires_primary_match_and_unverified_range():
    fields = {
        "eligibility_conditions": [{
            "item_id": "EL-001", "item_status": "unverified",
            "source_value": None, "normalized_value": None, "evidence_quote": None,
            "source_location": _location(None), "review_required": True,
            "review_reasons": ["incomplete_coverage"], "review_note": "OCR 범위가 불완전함",
        }],
    }
    coverage = {"status": "partial", "issues": [{"reason": "partial_ocr_failure", "source_location": _location()}]}
    review_evidence = build_review_evidence(fields, coverage)
    assert not validate_analysis_result_semantics({
        "fields": fields, "coverage": coverage, "review_evidence": review_evidence,
    })

    invalid = deepcopy(review_evidence)
    invalid[0]["unavailable_ranges"] = []
    errors = validate_analysis_result_semantics({
        "fields": fields, "coverage": coverage, "review_evidence": invalid,
    })
    assert any("unavailable_ranges" in error for error in errors)


def test_current_success_and_failure_envelopes_are_built_without_partial_fields():
    success = json.loads((ROOT / "docs" / "examples" / "analysis_success.json").read_text())
    fields = success["analysis_result"]["fields"]
    envelope = build_success_envelope(
        request_context=success["request_context"],
        file_metadata=success["file"],
        fields=fields,
        document_input={"coverage": success["analysis_result"]["coverage"]},
        execution_metadata=success["execution_metadata"],
    )
    assert envelope["status"] == "success"
    assert envelope["analysis_result"]["coverage"] == success["analysis_result"]["coverage"]

    failure = json.loads(
        (ROOT / "docs" / "examples" / "failures" / "timeout_failure.json").read_text()
    )
    failed = build_failure_envelope(
        request_context=failure["request_context"],
        file_metadata=failure["file"],
        error=failure["error"],
        execution_metadata=failure["execution_metadata"],
    )
    assert failed["status"] == "failure"
    assert "analysis_result" not in failed
