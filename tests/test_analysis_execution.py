"""동기 분석 실행 경로의 결과 봉투 통합 회귀 테스트."""

from __future__ import annotations

import json
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from ai import analysis_execution
from ai import gemini_extractor
from api import service
from ai.extraction_errors import InferenceError, OutputValidationError
from ai.extraction_merger import merge_extraction
from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.extraction_validator import validate_cross_field_consistency
from ai.omission_detection import missing_field_signals
from extraction import ExtractionInputConfig, PreprocessingMode, adapt_extraction_input
from parser.document_parser import parse_document
from parser.errors import ParserTimeoutError
from preprocessing import build_common_document


@pytest.fixture(autouse=True)
def supported_input_path(monkeypatch):
    monkeypatch.setattr(analysis_execution, "_is_supported_file", lambda _path: True)


def _request_context() -> dict:
    return {
        "analysis_job_id": "job-test-001",
        "attempt_id": "attempt-test-001",
        "ai_execution_id": None,
    }


def test_cross_field_diagnostic_logs_rule_and_safe_ids_only(caplog):
    private = "private@example.invalid"
    result = {"fields": {field: [] for field in FIELDS}}
    result["fields"]["required_actions"] = [{
        "item_id": "ACT-001", "item_status": "present",
        "normalized_value": {
            "due_date": {"date_type": "exact_date"},
            "dependency_item_ids": ["DL-001", private],
        },
    }]
    with pytest.raises(OutputValidationError) as caught:
        validate_cross_field_consistency(result)
    analysis_execution._log_output_validation_failure(
        caught.value, "inference", {"analysis_job_id": "2046", "attempt_id": "42"}, "offline-test",
    )
    assert private not in caplog.text
    payload = json.loads(caplog.records[-1].message.removeprefix("ai_output_validation_failed "))
    assert payload["validation_step"] == "cross_field_consistency"
    assert payload["cross_field_issues"] == [
        {"rule": "INVALID_DEPENDENCY_REFERENCE", "item_id": "ACT-001", "related_item_ids": ["DL-001"]},
        {"rule": "INVALID_DEPENDENCY_REFERENCE", "item_id": "ACT-001", "related_item_ids": []},
        {"rule": "DUE_DATE_WITHOUT_DEADLINE", "item_id": "ACT-001", "related_item_ids": ["DL-001"]},
    ]


def _file_metadata() -> dict:
    return {
        "original_filename": "notice.hwp",
        "declared_media_type": "application/x-hwp",
        "detected_file_type": "hwp",
        "detected_media_type": "application/x-hwp",
        "sha256": "a" * 64,
    }


def _parsed_success() -> dict:
    return {
        "status": "success",
        "file_type": "hwp",
        "result": {"blocks": [{"text": "분석할 안내문", "location": "Section0/paragraph_1"}]},
    }


@pytest.mark.parametrize("source,expected", [
    ("발표일: 2026.11.11. 지원 자격 및 신청 안내", {}),
    ("모집마감: 2026.11.11.", {"final_deadlines": 0}),
    ("지원 자격: 국내 대학 2학년 이상 재학생", {"eligibility_conditions": 0}),
])
def test_all_not_found_distinguishes_contextual_evidence(source, expected):
    parsed = _parsed_success()
    parsed["result"]["blocks"][0]["text"] = source
    doc = adapt_extraction_input(build_common_document(parsed), document_id="omission-test",
                                 config=ExtractionInputConfig(budget=100_000, measure=len)).document_input
    fields = merge_extraction({"fields": {field: [] for field in FIELDS}}, doc).result["fields"]
    assert missing_field_signals(fields, doc) == expected
    assert all(item[0]["item_status"] == "not_found" and not item[0]["review_required"] for item in fields.values())
    fields["required_actions"][0]["item_status"] = "present"
    assert missing_field_signals(fields, doc) == expected
    for field in expected:
        fields[field][0]["item_status"] = "present"
    assert missing_field_signals(fields, doc) == {}


def test_jpg_step3_has_contextual_eligibility_and_deadline_candidates(monkeypatch):
    # Exercise the real OCR candidates even on slower test hosts. This test
    # checks candidate recovery, while production still bounds the contrast pass.
    monkeypatch.setattr("parser.image_ocr.CONTRAST_PASS_SECONDS", 15.0)
    path = Path(__file__).resolve().parents[1] / "samples" / "test_notice.jpg"
    parsed = parse_document(str(path))
    assert parsed["status"] == "success"
    # The title and one noisy condition may each use one additional region pass.
    assert parsed["result"]["ocr_pass_count"] <= 7
    doc = adapt_extraction_input(build_common_document(parsed), document_id="jpg-step3-offline",
                                 config=ExtractionInputConfig(budget=100_000, measure=len)).document_input
    fields = merge_extraction({"fields": {field: [] for field in FIELDS}}, doc).result["fields"]
    signals = missing_field_signals(fields, doc)
    assert signals.keys() == {"eligibility_conditions", "final_deadlines"}
    assert any(c["normalized_value"]["end_iso"] == "2026-11-11" for c in doc["date_candidates"] if c["normalized_value"])
    assert doc["paragraphs"][signals["eligibility_conditions"]]["source_location"]["image_region"]["unit"] == "pixel"
    assert any("3.5이상" in "".join(p["text"].split()) for p in doc["paragraphs"])


def test_png_recovers_income_context_and_preserves_gpa_and_deadline(monkeypatch):
    monkeypatch.setattr("parser.image_ocr.CONTRAST_PASS_SECONDS", 15.0)
    path = Path(__file__).resolve().parents[1] / "samples" / "test.png"
    parsed = parse_document(str(path))
    assert parsed["status"] == "success"
    assert parsed["result"]["ocr_pass_count"] <= 5
    doc = adapt_extraction_input(build_common_document(parsed), document_id="png-step3-offline",
                                 config=ExtractionInputConfig(budget=100_000, measure=len)).document_input
    anchor_paragraphs = {"".join(p["text"].split()): p for p in doc["paragraphs"]}
    income = next(p for text, p in anchor_paragraphs.items() if "소득분위6분위이내" in text)
    assert income["source_location"]["image_region"]["unit"] == "pixel"
    assert any("3.8이상" in text for text in anchor_paragraphs)
    assert any(c["normalized_value"]["end_iso"] == "2026-10-01"
               for c in doc["date_candidates"] if c["normalized_value"])


def test_suspected_omission_logs_without_manufacturing_a_review_item(monkeypatch, caplog):
    parsed = _parsed_success()
    source = "모집마감: 2026.11.11. 비공개문서"
    parsed["result"]["blocks"][0]["text"] = source
    monkeypatch.setattr(analysis_execution, "parse_document", lambda *_args, **_kwargs: parsed)

    def extract(adapter, *_args, **_kwargs):
        result = merge_extraction({"fields": {field: [] for field in FIELDS}}, adapter.document_input)
        return result, {"attempts": 1, "model": "models/test"}

    monkeypatch.setattr(analysis_execution, "extract_information_with_metadata", extract)
    result = analysis_execution.execute_document_analysis(
        file_path="notice.hwp", document_id="omission-contract", request_context=_request_context(),
        file_metadata=_file_metadata(), system_instruction="synthetic",
        input_config=ExtractionInputConfig(budget=100_000, measure=len), hybrid=True, deployed_contract_enabled=True,
    )
    assert result["status"] == "success"
    assert "ai_extraction_omission_suspected" in caplog.text
    assert '"candidate_input_indices":{"final_deadlines":0}' in caplog.text
    assert source not in caplog.text


def test_execution_builds_current_success_envelope_from_adapted_result(monkeypatch, tmp_path):
    source = tmp_path / "backend-owned-notice.hwp"
    source.write_bytes(b"backend owns this original")
    original_bytes = source.read_bytes()
    before_paths = {path.name for path in tmp_path.iterdir()}
    monkeypatch.setattr(analysis_execution, "parse_document", lambda *_args, **_kwargs: _parsed_success())

    def fake_extract(adapter, *_args, **_kwargs):
        fields = normalize_extraction(
            {"fields": {field: [] for field in FIELDS}},
            adapter.document_input,
        )["fields"]
        return {"fields": fields}, {
            "model": "models/test",
            "attempts": 1,
            "usage": {"input_tokens": 1},
        }

    monkeypatch.setattr(analysis_execution, "extract_information_with_metadata", fake_extract)
    result = analysis_execution.execute_document_analysis(
        file_path=str(source),
        document_id="run-001",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
            partial_coverage_contract_enabled=True,
        ),
        current_contract_enabled=True,
    )

    assert result["status"] == "success"
    assert result["contract_schema_version"] == "0.2.0"
    assert result["result_schema_version"] == "1.1.0"
    assert result["analysis_result"]["coverage"] == {"status": "complete", "issues": []}
    assert result["execution_metadata"]["stage_durations"]["inference"]["status"] == "completed"
    stages = result["execution_metadata"]["stage_durations"]
    assert stages["output_validation"]["status"] == "completed"
    assert stages["output_validation"]["duration_ms"] > 0
    assert result["execution_metadata"]["total_duration_ms"] >= max(
        stage["duration_ms"] for stage in stages.values()
    )
    assert source.read_bytes() == original_bytes
    assert {path.name for path in tmp_path.iterdir()} == before_paths


@pytest.mark.parametrize("job_id", ["2013", "private-person@example.invalid"])
def test_quote_failure_log_uses_safe_structured_fields(monkeypatch, caplog, job_id):
    original = "비공개 원문과 개인정보 alice@example.invalid"
    quote = "비공개 모델 인용 bob@example.invalid"
    parsed = _parsed_success()
    parsed["result"]["blocks"][0]["text"] = original
    monkeypatch.setattr(analysis_execution, "parse_document", lambda *args, **kwargs: parsed)

    def fail_quote(adapter, *args, **kwargs):
        fields = {field: [] for field in FIELDS}
        fields["eligibility_conditions"] = [{
            "item_status": "present", "paragraph_index": 0, "evidence_quote": quote,
        }]
        normalize_extraction({"fields": fields}, adapter.document_input)

    monkeypatch.setattr(analysis_execution, "extract_information_with_metadata", fail_quote)
    result = analysis_execution.execute_document_analysis(
        file_path="private-document.hwp", document_id="quote-regression",
        request_context={"analysis_job_id": job_id, "attempt_id": "9", "ai_execution_id": None},
        file_metadata=_file_metadata(), system_instruction="private-test-api-key",
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
        deployed_contract_enabled=True,
    )

    prefix = "ai_output_validation_failed "
    [message] = [record.message for record in caplog.records if record.message.startswith(prefix)]
    for secret in (original, quote, "alice@example.invalid", "bob@example.invalid",
                   "private-person@example.invalid", "private-document.hwp", "private-test-api-key"):
        assert secret not in caplog.text
    diagnostic = json.loads(message.removeprefix(prefix))
    assert UUID(diagnostic.pop("ai_execution_id")).version == 4
    assert diagnostic == {
        "analysis_job_id": "2013" if job_id == "2013" else None,
        "attempt_id": "9", "failed_stage": "inference", "validation_step": "quote_matching",
        "error_code": "OUTPUT_VALIDATION_FAILED", "reason": "QUOTE_NOT_IN_SOURCE",
        "field": "eligibility_conditions", "item_index": 0, "input_paragraph_index": 0,
        "quote_length": len(quote), "paragraph_length": len(original),
        "normalization_applied": True, "candidate_count": 0, "restoration_reason": "no_match",
        "lint_rule_id": None, "schema_rule": None, "json_error_offset": None,
        "recovery_outcome": None,
    }
    assert result["error"]["code"] == "OUTPUT_VALIDATION_FAILED"
    assert result["request_context"]["ai_execution_id"] is None
    assert "analysis_result" not in result


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
def test_retry_reuses_upload_and_parser_and_cleans_temp(monkeypatch, caplog, outcome):
    parse_paths = []
    deadline = datetime.now(timezone.utc) + timedelta(seconds=55)
    private_text = "개인정보 private-doc@example.invalid"
    private_response = '{"private_key@example.invalid":'
    private_key = "private-fake-api-key"
    monkeypatch.setenv("GEMINI_API_KEY", private_key)
    monkeypatch.setattr(service, "validate_file_format", lambda *_: None)

    def parse(path, **kwargs):
        parse_paths.append(Path(path))
        assert Path(path).read_bytes() == b"uploaded bytes"
        assert kwargs["deadline_at"] == deadline
        parsed = _parsed_success()
        parsed["result"]["blocks"][0]["text"] = private_text
        return parsed

    monkeypatch.setattr(analysis_execution, "parse_document", parse)
    client = MagicMock()
    malformed = SimpleNamespace(text=private_response, usage_metadata=None)
    valid = SimpleNamespace(text=json.dumps({"fields": {field: [] for field in FIELDS}}), usage_metadata=None)
    client.models.generate_content.side_effect = {
        "success": [malformed, valid], "failure": [malformed, malformed],
        "timeout": [malformed, TimeoutError("private sdk timeout")],
    }[outcome]
    monkeypatch.setattr(gemini_extractor.genai, "Client", lambda **_kwargs: client)
    upload = SimpleNamespace(filename="private.hwp", content_type="application/x-hwp",
                             read=AsyncMock(side_effect=[b"uploaded bytes", b""]))
    metadata = SimpleNamespace(analysis_job_id="2017", attempt_id="13", timezone="Asia/Seoul",
                               deadline_at=deadline)
    result = asyncio.run(service.analyze_uploaded_file(
        upload, metadata, "synthetic", ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    ))
    [path] = parse_paths
    assert not path.parent.exists()
    assert result["request_context"]["analysis_job_id"] == "2017"
    assert result["request_context"]["attempt_id"] == "13"
    assert metadata.deadline_at == deadline
    assert client.models.generate_content.call_count == 2
    first, second = client.models.generate_content.call_args_list
    assert first.kwargs["contents"] == second.kwargs["contents"]
    assert result["status"] == ("success" if outcome == "success" else "failure")
    if outcome != "success":
        assert "analysis_result" not in result
        assert result["error"]["code"] == ("EXECUTION_TIMEOUT" if outcome == "timeout" else "OUTPUT_VALIDATION_FAILED")
    prefix = "ai_output_validation_failed "
    event = next(json.loads(record.message.removeprefix(prefix))
                 for record in caplog.records if record.message.startswith(prefix))
    assert event["validation_step"] == "json_parsing"
    assert event["attempts"] == 1
    assert event["next_retry_type"] == "output_regeneration"
    assert event["remaining_ms"] > 0
    assert event["json_error_offset"] is not None
    for private in (private_text, private_response, private_key, "private.hwp", "private sdk timeout"):
        assert private not in caplog.text


def test_execution_returns_failure_envelope_without_partial_fields(monkeypatch):
    monkeypatch.setattr(
        analysis_execution,
        "parse_document",
        lambda *_args, **_kwargs: {"status": "failure", "error": {"code": "OCR_FAILED"}},
    )
    result = analysis_execution.execute_document_analysis(
        file_path="backend-owned-notice.pdf",
        document_id="run-002",
        request_context=_request_context(),
        file_metadata={**_file_metadata(), "original_filename": "notice.pdf", "detected_file_type": "pdf", "declared_media_type": "application/pdf", "detected_media_type": "application/pdf"},
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
            partial_coverage_contract_enabled=True,
        ),
    )

    assert result["status"] == "failure"
    assert result["contract_schema_version"] == "0.1.1"
    assert result["result_schema_version"] == "1.0.0"
    assert result["error"]["code"] == "OCR_FAILED"
    assert "analysis_result" not in result


def test_execution_preserves_actual_inference_attempt_metadata_on_failure(monkeypatch):
    monkeypatch.setattr(analysis_execution, "parse_document", lambda *_args, **_kwargs: _parsed_success())

    def fail_after_call(*_args, **_kwargs):
        error = InferenceError("synthetic network", reason="NETWORK_ERROR", retryable=True)
        error.inference_metadata = {
            "attempts": 3,
            "model": "models/test",
            "usage": {"input_tokens": 17},
            "usage_status": "partial",
        }
        raise error

    monkeypatch.setattr(
        analysis_execution,
        "extract_information_with_metadata",
        fail_after_call,
    )
    result = analysis_execution.execute_document_analysis(
        file_path="backend-owned-notice.hwp",
        document_id="run-003",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    assert result["status"] == "failure"
    assert result["error"]["failed_stage"] == "inference"
    assert result["execution_metadata"]["inference_call_count"] == 3
    assert result["execution_metadata"]["gemini_model_id"] == "models/test"
    assert result["execution_metadata"]["usage_status"] == "partial"
    assert result["execution_metadata"]["input_tokens"] == 17


def test_execution_stops_before_parser_when_deadline_is_expired(monkeypatch):
    called = False

    def forbidden_parse(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("deadline 이후 파서를 시작하면 안 됩니다.")

    monkeypatch.setattr(analysis_execution, "parse_document", forbidden_parse)
    result = analysis_execution.execute_document_analysis(
        file_path="backend-owned-notice.hwp",
        document_id="run-004",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
        deadline_at="2000-01-01T00:00:00+00:00",
    )
    assert called is False
    assert result["error"]["code"] == "EXECUTION_TIMEOUT"
    assert result["error"]["failed_stage"] == "input_validation"


def test_execution_rejects_invalid_file_before_parser(monkeypatch):
    called = False

    def forbidden_parse(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("입력 검증 실패 뒤 파서를 시작하면 안 됩니다.")

    monkeypatch.setattr(analysis_execution, "_is_supported_file", lambda _path: False)
    monkeypatch.setattr(analysis_execution, "parse_document", forbidden_parse)
    result = analysis_execution.execute_document_analysis(
        file_path="missing.pdf",
        document_id="run-invalid-input",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    stages = result["execution_metadata"]["stage_durations"]
    assert called is False
    assert result["error"]["code"] == "INPUT_VALIDATION_FAILED"
    assert result["error"]["failed_stage"] == "input_validation"
    assert stages["input_validation"]["status"] == "failed"
    assert stages["parsing"] == {"status": "not_started", "duration_ms": 0}


def test_execution_assigns_boundary_timeout_to_stage_not_yet_started(monkeypatch):
    checks = 0

    def timeout_before_preprocessing(*_args, **_kwargs):
        nonlocal checks
        checks += 1
        if checks == 2:
            raise ParserTimeoutError("synthetic deadline")
        return None

    monkeypatch.setattr(analysis_execution, "remaining_seconds", timeout_before_preprocessing)
    monkeypatch.setattr(analysis_execution, "parse_document", lambda *_args, **_kwargs: _parsed_success())
    result = analysis_execution.execute_document_analysis(
        file_path="backend-owned-notice.hwp",
        document_id="run-timeout-boundary",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    stages = result["execution_metadata"]["stage_durations"]
    assert result["error"]["code"] == "EXECUTION_TIMEOUT"
    assert result["error"]["failed_stage"] == "preprocessing"
    assert stages["preprocessing"]["status"] == "failed"
    assert stages["inference"]["status"] == "not_started"
    assert "analysis_result" not in result


def test_timeout_before_inference_does_not_record_unstarted_model_call(monkeypatch):
    checks = 0
    model_called = False

    def timeout_after_preprocessing(*_args, **_kwargs):
        nonlocal checks
        checks += 1
        if checks == 3:
            raise ParserTimeoutError("synthetic deadline")
        return None

    def forbidden_extract(*_args, **_kwargs):
        nonlocal model_called
        model_called = True
        raise AssertionError("deadline 뒤 모델 호출을 시작하면 안 됩니다.")

    monkeypatch.setattr(analysis_execution, "remaining_seconds", timeout_after_preprocessing)
    monkeypatch.setattr(analysis_execution, "parse_document", lambda *_args, **_kwargs: _parsed_success())
    monkeypatch.setattr(analysis_execution, "extract_information_with_metadata", forbidden_extract)
    result = analysis_execution.execute_document_analysis(
        file_path="backend-owned-notice.hwp",
        document_id="run-timeout-before-inference",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    stages = result["execution_metadata"]["stage_durations"]
    assert model_called is False
    assert result["error"]["code"] == "EXECUTION_TIMEOUT"
    assert result["error"]["failed_stage"] == "preprocessing"
    assert stages["preprocessing"]["status"] == "failed"
    assert stages["inference"] == {"status": "not_started", "duration_ms": 0}
    assert result["execution_metadata"]["inference_call_count"] == 0


def test_execution_keeps_partial_ocr_fail_closed_by_default(monkeypatch):
    called = False
    parsed = {
        "status": "success",
        "file_type": "pdf",
        "stage_metrics": {"ocr_duration_ms": 7},
        "pages": [{
            "page": 1,
            "coordinate_system": {
                "width": 600, "height": 800, "unit": "point", "space": "unrotated_page",
            },
            "blocks": [{"text": "기존 텍스트", "bbox": [0, 0, 20, 20], "source": "native"}],
            "ocr_attempted": True,
            "ocr_warnings": [{"type": "PARTIAL_OCR_FAILURE"}],
        }],
    }
    monkeypatch.setattr(analysis_execution, "parse_document", lambda *_args, **_kwargs: parsed)

    def forbidden_extract(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("닫힌 계약 게이트에서 Gemini 호출을 시작하면 안 됩니다.")

    monkeypatch.setattr(analysis_execution, "extract_information_with_metadata", forbidden_extract)
    result = analysis_execution.execute_document_analysis(
        file_path="backend-owned-notice.pdf",
        document_id="run-005",
        request_context=_request_context(),
        file_metadata={**_file_metadata(), "original_filename": "notice.pdf", "detected_file_type": "pdf", "declared_media_type": "application/pdf", "detected_media_type": "application/pdf"},
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    assert called is False
    assert result["status"] == "failure"
    assert result["error"]["code"] == "OCR_FAILED"
    assert result["error"]["failed_stage"] == "ocr"
    assert "analysis_result" not in result
    stages = result["execution_metadata"]["stage_durations"]
    assert stages["parsing"]["status"] == "completed"
    assert stages["ocr"]["status"] == "failed"
    assert stages["ocr"]["duration_ms"] > 0
    assert stages["preprocessing"] == {"status": "not_started", "duration_ms": 0}


def test_execution_propagates_nondefault_margin_to_parser_ocr_and_gemini(monkeypatch):
    captured = {}

    def parser_ocr_entrypoint(*_args, **kwargs):
        captured["parser_ocr_margin"] = kwargs["return_margin_sec"]
        return _parsed_success()

    def fake_extract(adapter, *_args, **kwargs):
        captured["gemini_margin"] = kwargs["return_margin_sec"]
        fields = normalize_extraction(
            {"fields": {field: [] for field in FIELDS}},
            adapter.document_input,
        )["fields"]
        return {"fields": fields}, {
            "model": "models/test",
            "attempts": 1,
            "usage": {"input_tokens": 1},
        }

    monkeypatch.setattr(analysis_execution, "parse_document", parser_ocr_entrypoint)
    monkeypatch.setattr(analysis_execution, "extract_information_with_metadata", fake_extract)

    result = analysis_execution.execute_document_analysis(
        file_path="backend-owned-notice.hwp",
        document_id="run-margin-001",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
        return_margin_sec=7.5,
    )

    assert result["status"] == "success"
    assert captured == {"parser_ocr_margin": 7.5, "gemini_margin": 7.5}


def test_execution_records_fatal_ocr_and_parsing_failures_at_distinct_boundaries(monkeypatch):
    for code, failed_stage, earlier_status in (
        ("OCR_FAILED", "ocr", "completed"),
        ("PARSING_FAILED", "parsing", "failed"),
    ):
        monkeypatch.setattr(
            analysis_execution,
            "parse_document",
            lambda *_args, _code=code, **_kwargs: {
                "status": "failure",
                "error": {"code": _code},
            },
        )
        result = analysis_execution.execute_document_analysis(
            file_path="backend-owned-notice.pdf",
            document_id=f"run-{code}",
            request_context=_request_context(),
            file_metadata={
                **_file_metadata(),
                "original_filename": "notice.pdf",
                "detected_file_type": "pdf",
                "declared_media_type": "application/pdf",
                "detected_media_type": "application/pdf",
            },
            system_instruction="synthetic",
            input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
        )
        stages = result["execution_metadata"]["stage_durations"]
        assert result["error"]["failed_stage"] == failed_stage
        assert stages[failed_stage]["status"] == "failed"
        assert stages["parsing"]["status"] == earlier_status
        assert stages["preprocessing"]["status"] == "not_started"
        assert "analysis_result" not in result


def test_execution_records_preprocessing_failure_without_later_work(monkeypatch):
    monkeypatch.setattr(analysis_execution, "parse_document", lambda *_args, **_kwargs: _parsed_success())
    monkeypatch.setattr(
        analysis_execution,
        "adapt_extraction_input",
        lambda *_args, **_kwargs: SimpleNamespace(
            status="failure",
            failure={
                "category": "internal",
                "code": "INTERNAL_ERROR",
                "message": "synthetic preprocessing failure",
                "retryable": False,
                "requires_reupload": False,
                "failed_stage": "preprocessing",
            },
        ),
    )
    result = analysis_execution.execute_document_analysis(
        file_path="backend-owned-notice.hwp",
        document_id="run-preprocessing-failure",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    stages = result["execution_metadata"]["stage_durations"]
    assert result["error"]["failed_stage"] == "preprocessing"
    assert stages["preprocessing"]["status"] == "failed"
    assert stages["inference"]["status"] == "not_started"
    assert "analysis_result" not in result


def test_output_validation_failure_keeps_completed_inference_metadata(monkeypatch):
    monkeypatch.setattr(analysis_execution, "parse_document", lambda *_args, **_kwargs: _parsed_success())

    def fake_extract(adapter, *_args, **_kwargs):
        fields = normalize_extraction(
            {"fields": {field: [] for field in FIELDS}},
            adapter.document_input,
        )["fields"]
        return {"fields": fields}, {"model": "models/test", "attempts": 1}

    monkeypatch.setattr(analysis_execution, "extract_information_with_metadata", fake_extract)
    monkeypatch.setattr(
        analysis_execution,
        "build_legacy_success_envelope",
        lambda **_kwargs: (_ for _ in ()).throw(
            OutputValidationError("synthetic invalid output", reason="SCHEMA_MISMATCH")
        ),
    )
    result = analysis_execution.execute_document_analysis(
        file_path="backend-owned-notice.hwp",
        document_id="run-output-failure",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF),
    )
    stages = result["execution_metadata"]["stage_durations"]
    assert result["error"]["code"] == "OUTPUT_VALIDATION_FAILED"
    assert result["error"]["failed_stage"] == "output_validation"
    assert stages["inference"]["status"] == "completed"
    assert stages["output_validation"]["status"] == "failed"
    assert result["execution_metadata"]["inference_call_count"] == 1
    assert "analysis_result" not in result

def test_output_validation_timeout_keeps_inference_metadata(monkeypatch):
    validation_completed = False

    monkeypatch.setattr(
        analysis_execution,
        "parse_document",
        lambda *_args, **_kwargs: _parsed_success(),
    )

    def fake_extract(adapter, *_args, **_kwargs):
        fields = normalize_extraction(
            {"fields": {field: [] for field in FIELDS}},
            adapter.document_input,
        )["fields"]

        return {"fields": fields}, {
            "model": "models/test",
            "attempts": 1,
            "usage": {"input_tokens": 17},
        }

    original_build = analysis_execution.build_legacy_success_envelope

    def tracked_build(**kwargs):
        nonlocal validation_completed

        envelope = original_build(**kwargs)
        validation_completed = True

        return envelope

    def check_deadline(*_args, **_kwargs):
        if validation_completed:
            raise ParserTimeoutError("synthetic deadline")

    monkeypatch.setattr(
        analysis_execution,
        "extract_information_with_metadata",
        fake_extract,
    )

    monkeypatch.setattr(
        analysis_execution,
        "build_legacy_success_envelope",
        tracked_build,
    )

    monkeypatch.setattr(
        analysis_execution,
        "remaining_seconds",
        check_deadline,
    )

    result = analysis_execution.execute_document_analysis(
        file_path="backend-owned-notice.hwp",
        document_id="run-output-timeout",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
        ),
    )

    stages = result["execution_metadata"]["stage_durations"]

    assert validation_completed is True
    assert result["status"] == "failure"
    assert result["error"]["code"] == "EXECUTION_TIMEOUT"
    assert result["error"]["failed_stage"] == "output_validation"
    assert stages["inference"]["status"] == "completed"
    assert stages["output_validation"]["status"] == "failed"
    assert result["execution_metadata"]["inference_call_count"] == 1
    assert result["execution_metadata"]["input_tokens"] == 17
    assert "analysis_result" not in result
def test_execution_builds_deployed_success_envelope(monkeypatch):
    parsed = _parsed_success()
    parsed["result"]["blocks"][0]["text"] = (
        "2027년 장학금 신청 안내"
    )

    monkeypatch.setattr(
        analysis_execution,
        "parse_document",
        lambda *_args, **_kwargs: parsed,
    )

    def fake_extract(adapter, *_args, **_kwargs):
        fields = normalize_extraction(
            {"fields": {field: [] for field in FIELDS}},
            adapter.document_input,
        )["fields"]

        return {"fields": fields}, {
            "model": "models/test",
            "attempts": 1,
            "usage": {"input_tokens": 1},
        }

    monkeypatch.setattr(
        analysis_execution,
        "extract_information_with_metadata",
        fake_extract,
    )

    result = analysis_execution.execute_document_analysis(
        file_path="notice.hwp",
        document_id="deployed-test-001",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
        ),
        deployed_contract_enabled=True,
    )

    assert result["status"] == "success"
    assert result["contract_schema_version"] == "0.1.2"
    assert result["result_schema_version"] == "1.0.0"

    assert result["document_title"] == "2027년 장학금 신청 안내"

    statistics = result["execution_metadata"]["document_statistics"]

    assert statistics["page_count"] is None
    assert statistics["table_count"] is None
    assert statistics["paragraph_count"] == 1
    assert statistics["ocr_page_count"] == 0

    assert set(result["analysis_result"]) == {"fields"}


def test_execution_builds_deployed_failure_envelope(monkeypatch):
    monkeypatch.setattr(
        analysis_execution,
        "parse_document",
        lambda *_args, **_kwargs: {
            "status": "failure",
            "error": {"code": "OCR_FAILED"},
        },
    )

    result = analysis_execution.execute_document_analysis(
        file_path="notice.hwp",
        document_id="deployed-test-002",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
        ),
        deployed_contract_enabled=True,
    )

    assert result["status"] == "failure"
    assert result["contract_schema_version"] == "0.1.2"
    assert result["result_schema_version"] == "1.0.0"
    assert result["error"]["code"] == "OCR_FAILED"

    assert "analysis_result" not in result
    assert "document_title" not in result
    assert "document_statistics" not in result["execution_metadata"]
@pytest.mark.parametrize("failure_target", ["title", "statistics", "both"])
def test_deployed_metadata_failure_preserves_success(
    monkeypatch,
    failure_target,
):
    monkeypatch.setattr(
        analysis_execution,
        "parse_document",
        lambda *_args, **_kwargs: _parsed_success(),
    )

    def fake_extract(adapter, *_args, **_kwargs):
        fields = normalize_extraction(
            {"fields": {field: [] for field in FIELDS}},
            adapter.document_input,
        )["fields"]

        return {"fields": fields}, {
            "model": "models/test",
            "attempts": 1,
            "usage": {"input_tokens": 1},
        }

    def fail_metadata(*args, **kwargs):
        raise RuntimeError("Synthetic metadata failure")

    monkeypatch.setattr(
        analysis_execution,
        "extract_information_with_metadata",
        fake_extract,
    )

    if failure_target in {"title", "both"}:
        monkeypatch.setattr(
            analysis_execution,
            "extract_document_title",
            fail_metadata,
        )

    if failure_target in {"statistics", "both"}:
        monkeypatch.setattr(
            analysis_execution,
            "build_document_statistics",
            fail_metadata,
        )

    result = analysis_execution.execute_document_analysis(
        file_path="notice.hwp",
        document_id="metadata-failure-test",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
        ),
        deployed_contract_enabled=True,
    )

    assert result["status"] == "success"
    assert result["contract_schema_version"] == "0.1.2"
    assert set(result["analysis_result"]["fields"]) == set(FIELDS)

    if failure_target in {"title", "both"}:
        assert result["document_title"] is None

    statistics = result["execution_metadata"]["document_statistics"]

    if failure_target in {"statistics", "both"}:
        assert statistics == {
            "page_count": None,
            "table_count": None,
            "paragraph_count": None,
            "ocr_page_count": None,
        }
    else:
        assert statistics["paragraph_count"] == 1
        assert statistics["ocr_page_count"] == 0

def test_deployed_invalid_metadata_preserves_success(monkeypatch):
    monkeypatch.setattr(
        analysis_execution,
        "parse_document",
        lambda *_args, **_kwargs: _parsed_success(),
    )

    def fake_extract(adapter, *_args, **_kwargs):
        fields = normalize_extraction(
            {"fields": {field: [] for field in FIELDS}},
            adapter.document_input,
        )["fields"]

        return {"fields": fields}, {
            "model": "models/test",
            "attempts": 1,
            "usage": {"input_tokens": 1},
        }

    monkeypatch.setattr(
        analysis_execution,
        "extract_information_with_metadata",
        fake_extract,
    )

    monkeypatch.setattr(
        analysis_execution,
        "extract_document_title",
        lambda *_args: 123,
    )

    monkeypatch.setattr(
        analysis_execution,
        "build_document_statistics",
        lambda *_args: {
            "page_count": -1,
            "table_count": "invalid",
            "paragraph_count": 3,
            "ocr_page_count": True,
        },
    )

    result = analysis_execution.execute_document_analysis(
        file_path="notice.hwp",
        document_id="invalid-metadata-test",
        request_context=_request_context(),
        file_metadata=_file_metadata(),
        system_instruction="synthetic",
        input_config=ExtractionInputConfig(
            preprocessing_mode=PreprocessingMode.OFF,
        ),
        deployed_contract_enabled=True,
    )

    assert result["status"] == "success"
    assert result["document_title"] is None

    assert result["execution_metadata"]["document_statistics"] == {
        "page_count": None,
        "table_count": None,
        "paragraph_count": 3,
        "ocr_page_count": None,
    }
