"""합성 A/B/C 비교 계약 회귀 테스트."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from evaluation.pipeline_comparison import (
    ExtractionMode,
    build_hybrid_success_validation_case,
    get_mode_run,
    validate_comparison_semantics,
)
from evaluation.validators.validate_pipeline_comparisons import (
    ANSWER_SCHEMA_PATH,
    COMPARISON_SCHEMA_PATH,
    FIXTURES_PATH,
    SUCCESS_SCHEMA_PATH,
    build_validator,
    validate_fixture,
)


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def contract_data():
    comparison_schema = load_json(COMPARISON_SCHEMA_PATH)
    answer_schema = load_json(ANSWER_SCHEMA_PATH)
    success_schema = load_json(SUCCESS_SCHEMA_PATH)
    fixtures = load_json(FIXTURES_PATH)["fixtures"]
    return (
        build_validator(comparison_schema, answer_schema),
        success_schema,
        answer_schema,
        fixtures,
    )


def test_three_replay_fixtures_pass_both_validation_layers(contract_data):
    validator, success_schema, answer_schema, fixtures = contract_data
    assert len(fixtures) == 3
    for fixture in fixtures:
        assert validate_fixture(fixture, validator, success_schema, answer_schema) == []


def test_each_fixture_has_exactly_one_run_per_mode(contract_data):
    _, _, _, fixtures = contract_data
    for fixture in fixtures:
        for mode in ExtractionMode:
            assert get_mode_run(fixture, mode)["mode"] == mode.value


def test_a_and_b_payloads_cannot_masquerade_as_success(contract_data):
    validator, _, _, fixtures = contract_data
    invalid = copy.deepcopy(fixtures[0])
    get_mode_run(invalid, ExtractionMode.RULE_ONLY)["payload"]["status"] = "success"
    assert list(validator.iter_errors(invalid))

    invalid = copy.deepcopy(fixtures[0])
    get_mode_run(invalid, ExtractionMode.GEMINI_ONLY)["payload"][
        "contract_schema_version"
    ] = "0.1.1"
    assert list(validator.iter_errors(invalid))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("synthetic", False),
        ("execution_origin", "LIVE_GEMINI"),
        ("measurement_status", "measured"),
    ],
)
def test_replay_metadata_cannot_claim_live_measurement(contract_data, key, value):
    validator, _, _, fixtures = contract_data
    invalid = copy.deepcopy(fixtures[0])
    invalid[key] = value
    assert list(validator.iter_errors(invalid))


def test_success_adapter_accepts_only_hybrid_synthetic_replay(contract_data):
    _, _, _, fixtures = contract_data
    validation_case = build_hybrid_success_validation_case(fixtures[0])
    assert validation_case["synthetic"] is True
    assert validation_case["execution_origin"] == "FIXTURE_REPLAY"
    assert validation_case["measurement_status"] == "not_measured"
    envelope = validation_case["success_envelope"]
    assert envelope["status"] == "success"
    assert envelope["execution_metadata"]["usage_status"] == "not_available"
    assert envelope["execution_metadata"]["input_tokens"] is None

    invalid = copy.deepcopy(fixtures[0])
    invalid["measurement_status"] = "measured"
    with pytest.raises(ValueError, match="not_measured"):
        build_hybrid_success_validation_case(invalid)


def test_merge_records_reject_unknown_candidate(contract_data):
    validator, _, _, fixtures = contract_data
    invalid = copy.deepcopy(fixtures[0])
    hybrid = get_mode_run(invalid, ExtractionMode.HYBRID)
    hybrid["payload"]["merge_records"][0]["rule_candidate_ids"] = ["C-999"]
    assert not list(validator.iter_errors(invalid))
    errors = validate_comparison_semantics(invalid)
    assert any("존재하지 않는 규칙 후보" in error for error in errors)


def test_duplicate_candidate_and_record_ids_are_rejected(contract_data):
    _, _, _, fixtures = contract_data
    invalid = copy.deepcopy(fixtures[0])
    rule = get_mode_run(invalid, ExtractionMode.RULE_ONLY)
    candidates = rule["payload"]["date_candidates"]
    candidates[1]["candidate_id"] = candidates[0]["candidate_id"]
    assert any("candidate_id" in error for error in validate_comparison_semantics(invalid))

    invalid = copy.deepcopy(fixtures[0])
    hybrid = get_mode_run(invalid, ExtractionMode.HYBRID)
    records = hybrid["payload"]["merge_records"]
    records[1]["record_id"] = records[0]["record_id"]
    assert any("record_id" in error for error in validate_comparison_semantics(invalid))


@pytest.mark.parametrize(
    ("decision_code", "candidate_ids", "expected"),
    [
        ("RULE_GEMINI_AGREEMENT", [], "규칙 후보와 present"),
        ("SOURCE_CONFLICT", [], "복수 후보"),
        ("NO_EXTRACTED_VALUE", [], "not_found"),
    ],
)
def test_decision_code_must_match_item_semantics(
    contract_data,
    decision_code,
    candidate_ids,
    expected,
):
    _, _, _, fixtures = contract_data
    invalid = copy.deepcopy(fixtures[0])
    hybrid = get_mode_run(invalid, ExtractionMode.HYBRID)
    record = hybrid["payload"]["merge_records"][0]
    record["decision_code"] = decision_code
    record["rule_candidate_ids"] = candidate_ids
    assert any(expected in error for error in validate_comparison_semantics(invalid))


def test_normalization_unresolved_preserves_rule_candidate_trace(contract_data):
    _, _, _, fixtures = contract_data
    candidate = copy.deepcopy(fixtures[0])
    hybrid = get_mode_run(candidate, ExtractionMode.HYBRID)
    record = next(
        item
        for item in hybrid["payload"]["merge_records"]
        if item["field_name"] == "periods"
    )
    period = next(
        item
        for item in hybrid["payload"]["result"]["fields"]["periods"]
        if item["item_id"] == record["item_id"]
    )
    period["normalized_value"].update(
        {
            "date_type": "ambiguous",
            "start_iso": None,
            "end_iso": None,
            "timezone": None,
            "precision": "unknown",
        }
    )
    record["decision_code"] = "NORMALIZATION_UNRESOLVED"
    assert record["rule_candidate_ids"]
    assert validate_comparison_semantics(candidate) == []


def test_comparison_schema_itself_is_valid():
    Draft202012Validator.check_schema(load_json(COMPARISON_SCHEMA_PATH))
