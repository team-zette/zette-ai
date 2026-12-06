"""A/B/C 기능 재생, 전처리 격리, fixture/live provider 경계 테스트."""

from __future__ import annotations

from dataclasses import asdict, replace
import json

import pytest

from ai import gemini_extractor
from ai.date_value_utils import iso_equal
from ai.evaluate_extraction import replay_function_paths
from ai.extraction_merger import HybridMergeResult
from evaluation.pipeline_comparison import ExecutionOrigin, ExtractionMode, get_mode_run
from evaluation.pipeline_runner import (
    FixtureReplayProvider,
    LiveGeminiProvider,
    PipelineConfig,
    fixture_config,
    run_fixture_comparison,
    run_preprocessing_comparison,
)
from evaluation.validators.validate_pipeline_comparisons import (
    ANSWER_SCHEMA_PATH,
    COMPARISON_SCHEMA_PATH,
    SUCCESS_SCHEMA_PATH,
    build_validator,
    load_json,
    validate_fixture,
)
from extraction import PreprocessingMode
from preprocessing import build_common_document


EXAMPLE_IDS = (
    "multiple_schedules",
    "conflicting_deadlines",
    "missing_information",
)


@pytest.fixture(scope="module")
def comparison_contract():
    comparison_schema = load_json(COMPARISON_SCHEMA_PATH)
    answer_schema = load_json(ANSWER_SCHEMA_PATH)
    return (
        build_validator(comparison_schema, answer_schema),
        load_json(SUCCESS_SCHEMA_PATH),
        answer_schema,
    )


def test_pipeline_config_defaults_to_hybrid_fixture_replay():
    config = PipelineConfig()
    assert config.mode == ExtractionMode.HYBRID
    assert config.execution_origin == ExecutionOrigin.FIXTURE_REPLAY
    assert config.preprocessing_mode == PreprocessingMode.OFF
    config.validate()


@pytest.mark.parametrize("example_id", EXAMPLE_IDS)
@pytest.mark.parametrize("preprocessing_mode", [PreprocessingMode.OFF, PreprocessingMode.ON])
def test_three_function_paths_replay_and_validate_separate_contracts(
    example_id,
    preprocessing_mode,
    comparison_contract,
):
    validator, success_schema, answer_schema = comparison_contract
    fixture = run_fixture_comparison(
        example_id,
        preprocessing_mode=preprocessing_mode,
    )

    assert validate_fixture(fixture, validator, success_schema, answer_schema) == []
    assert [run["mode"] for run in fixture["runs"]] == [
        "RULE_ONLY",
        "GEMINI_ONLY",
        "HYBRID",
    ]
    assert fixture["execution_origin"] == "FIXTURE_REPLAY"
    assert fixture["measurement_status"] == "not_measured"
    gemini_payload = get_mode_run(fixture, ExtractionMode.GEMINI_ONLY)["payload"]
    assert "status" not in gemini_payload
    assert "contract_schema_version" not in gemini_payload


def test_fixture_replay_has_no_api_key_or_external_call_dependency(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    def forbidden_client(*_args, **_kwargs):
        raise AssertionError("fixture 재생에서 Gemini 클라이언트를 생성했습니다.")

    monkeypatch.setattr(gemini_extractor, "_make_client", forbidden_client)
    fixture = run_fixture_comparison("multiple_schedules")
    assert fixture["execution_origin"] == "FIXTURE_REPLAY"
    assert FixtureReplayProvider.network_allowed is False


@pytest.mark.parametrize("example_id", EXAMPLE_IDS)
def test_preprocessing_comparison_is_input_boundary_not_performance_result(example_id):
    comparison = run_preprocessing_comparison(example_id)

    assert comparison["measurement_status"] == "not_measured"
    assert comparison["performance_evaluation"] is False
    assert comparison["quality_conclusion"] == "not_evaluated"
    assert comparison["variable_under_test"] == "preprocessing_mode"
    off, on = comparison["runs"]
    assert [off["input_variant"], on["input_variant"]] == [
        "PREPROCESSING_OFF",
        "PREPROCESSING_ON",
    ]
    assert off["config"]["versions"] == on["config"]["versions"]
    assert off["config"]["execution_origin"] == on["config"]["execution_origin"]
    assert off["config"]["mode"] == on["config"]["mode"] == "HYBRID"
    assert off["input_summary"]["document_complete"] is True
    assert on["input_summary"]["document_complete"] is True
    assert off["input_summary"]["selected_texts"] == on["input_summary"]["selected_texts"]
    assert off["input_summary"]["source_locations"] == on["input_summary"]["source_locations"]
    assert off["input_summary"]["candidate_ids"] == on["input_summary"]["candidate_ids"]
    assert off["input_summary"]["candidates"] == on["input_summary"]["candidates"]
    assert "result" not in off and "merge_records" not in off
    assert "result" not in on and "merge_records" not in on


def test_fixture_character_budget_is_explicitly_not_operational_tokens():
    config = fixture_config(preprocessing_mode=PreprocessingMode.ON)
    assert config.measurement_basis == "test_unicode_codepoints"
    assert config.input_budget == 100_000
    assert config.measure("가😀") == 2


def _valid_live_config(**changes):
    base = PipelineConfig(
        execution_origin=ExecutionOrigin.LIVE_GEMINI,
        preprocessing_mode=PreprocessingMode.ON,
        input_budget=100,
        measure=lambda text: len(text.split()),
        measurement_basis="operational_tokens",
        model_id="gemini-live-test",
        deadline_at="2026-11-15T12:00:00+09:00",
    )
    return replace(base, **changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"mode": ExtractionMode.GEMINI_ONLY},
        {"preprocessing_mode": PreprocessingMode.OFF},
        {"input_budget": None},
        {"measure": None},
        {"measurement_basis": "test_unicode_codepoints"},
        {"model_id": None},
        {"deadline_at": None},
    ],
)
def test_each_live_configuration_gate_fails_closed_independently(changes):
    config = _valid_live_config(**changes)
    with pytest.raises(ValueError):
        config.validate()


def test_fixture_rejects_operational_measurement_basis():
    config = PipelineConfig(
        preprocessing_mode=PreprocessingMode.ON,
        input_budget=100,
        measure=len,
        measurement_basis="operational_tokens",
    )
    with pytest.raises(ValueError, match="테스트용 문자 수"):
        config.validate()


def test_fixture_comparisons_reject_network_provider_before_loading():
    class NetworkProvider:
        network_allowed = True

        def __init__(self):
            self.load_calls = 0

        def load(self, _example_id):
            self.load_calls += 1
            raise AssertionError("네트워크 provider의 load가 호출되면 안 됩니다.")

    for runner in (run_fixture_comparison, run_preprocessing_comparison):
        provider = NetworkProvider()
        with pytest.raises(ValueError, match="네트워크 기능"):
            runner("multiple_schedules", provider=provider)
        assert provider.load_calls == 0


def test_iso_comparison_preserves_fractional_seconds():
    assert iso_equal("2027-03-01T12:00+09:00", "2027-03-01T12:00:00+09:00")
    assert not iso_equal(
        "2027-03-01T12:00:00.100+09:00",
        "2027-03-01T12:00:00.900+09:00",
    )


def test_live_provider_is_separate_and_passes_real_call_settings(monkeypatch):
    captured = {}

    def fake_extract(adapter, instruction, **kwargs):
        captured.update(adapter=adapter, instruction=instruction, kwargs=kwargs)
        return (
            HybridMergeResult(
                result={"fields": {}},
                merge_trace={
                    "trace_version": "test",
                    "records": [{"private_source": "노출되면 안 되는 원문"}],
                },
            ),
            {
                "model": kwargs["model_id"],
                "attempts": 1,
                "usage": {
                    "model": kwargs["model_id"],
                    "elapsed_sec": 1.25,
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "thinking_tokens": 5,
                    "total_tokens": 35,
                    "estimated_cost_usd": 0.01,
                    "private_source": "usage 내부 비공개 원문",
                },
                "merge_trace": {"private_source": "metadata 내부 비공개 원문"},
                "input_summary": {"selected_texts": ["metadata 내부 입력 요약"]},
            },
        )

    monkeypatch.setattr(gemini_extractor, "extract_information_with_metadata", fake_extract)
    config = _valid_live_config()
    document = build_common_document(
        {
            "status": "success",
            "file_type": "hwp",
            "result": {"blocks": [{"text": "합성 입력", "location": "Section0/paragraph_1"}]},
        }
    )

    run = LiveGeminiProvider().run(
        document,
        config,
        "합성 시스템 지침",
        document_id="live-provider-test",
    )

    assert run.mode == ExtractionMode.HYBRID
    assert run.result == {"fields": {}}
    assert run.provider_metadata["model"] == "gemini-live-test"
    assert run.provider_metadata["attempts"] == 1
    assert run.provider_metadata["usage"]["total_tokens"] == 35
    serialized = json.dumps(asdict(run), ensure_ascii=False)
    assert "merge_trace" not in serialized
    assert "input_summary" not in serialized
    assert "노출되면 안 되는 원문" not in serialized
    assert "합성 입력" not in serialized
    assert "usage 내부 비공개 원문" not in serialized
    assert "metadata 내부 비공개 원문" not in serialized
    assert "metadata 내부 입력 요약" not in serialized
    assert captured["kwargs"]["hybrid"] is True
    assert captured["kwargs"]["model_id"] == "gemini-live-test"
    assert captured["kwargs"]["deadline_at"] == config.deadline_at
    assert LiveGeminiProvider.network_allowed is True


@pytest.mark.parametrize(
    "metadata",
    [
        {"model": "gemini-live-test", "attempts": 1, "usage": "invalid"},
        {
            "model": "gemini-live-test",
            "attempts": 1,
            "usage": {"input_tokens": "민감 원문이 들어간 잘못된 값"},
        },
    ],
)
def test_live_provider_rejects_malformed_provider_metadata(monkeypatch, metadata):
    def fake_extract(*_args, **_kwargs):
        return HybridMergeResult(result={"fields": {}}, merge_trace={}), metadata

    monkeypatch.setattr(gemini_extractor, "extract_information_with_metadata", fake_extract)
    document = build_common_document(
        {
            "status": "success",
            "file_type": "hwp",
            "result": {"blocks": [{"text": "합성 입력", "location": "Section0/p1"}]},
        }
    )

    with pytest.raises(RuntimeError, match="메타데이터 형식"):
        LiveGeminiProvider().run(
            document,
            _valid_live_config(),
            "합성 시스템 지침",
            document_id="malformed-metadata-test",
        )


def test_process_response_warning_does_not_print_extracted_document_name(
    monkeypatch, capsys
):
    secret_name = "민감한_추출_서류명_987"
    response = type("SyntheticResponse", (), {"text": "{}"})()

    monkeypatch.setattr(
        gemini_extractor,
        "repair_document_quotes",
        lambda value, _: value,
    )

    monkeypatch.setattr(
        gemini_extractor,
        "normalize_extraction",
        lambda value, _, **kwargs: value,
    )

    monkeypatch.setattr(
        gemini_extractor,
        "validate_extraction_result",
        lambda _: None,
    )

    monkeypatch.setattr(
        gemini_extractor,
        "validate_grounding",
        lambda *args, **kwargs: None,
    )

    monkeypatch.setattr(
        gemini_extractor,
        "validate_cross_field_consistency",
        lambda _: None,
    )

    monkeypatch.setattr(
        gemini_extractor,
        "find_possible_omissions",
        lambda _: [secret_name],
    )

    gemini_extractor._process_response(
        response,
        {"document_complete": True, "paragraphs": []},
        "log-redaction-test",
    )

    output = capsys.readouterr().out
    assert "서류 항목 1건" in output
    assert secret_name not in output

def test_replay_cli_payload_never_claims_performance_measurement():
    payload = replay_function_paths(["missing_information"], "both")
    serialized = json.dumps(payload, ensure_ascii=False)
    assert payload["execution_origin"] == "FIXTURE_REPLAY"
    assert payload["measurement_status"] == "not_measured"
    assert payload["performance_evaluation"] is False
    assert "LIVE_GEMINI" not in serialized
    assert len(payload["comparisons"]) == 2
    assert len(payload["preprocessing_boundary_comparisons"]) == 1
