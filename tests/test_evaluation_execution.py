"""실제 API·미검수 문서를 사용하지 않는 실행/계측 계약 검사."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from evaluation import execution
from evaluation.pipeline_runner import FixtureReplayProvider, _intermediate
from extraction import ExtractionInputConfig, PreprocessingMode


class MockProvider:
    network_allowed = False

    def __init__(self, raw, usage=None):
        self.raw = raw
        self.inputs = []
        self.usage = usage

    def generate(self, model_input, config, deadline, budget):
        budget.reserve()
        self.inputs.append(deepcopy(model_input))
        return {"raw_response": self.raw, "attempts": [
            {"status": "success", "usage": self.usage, "raw_response": self.raw}]}


def sample(tmp_path, example_id="multiple_schedules"):
    case = FixtureReplayProvider().load(example_id)
    path = tmp_path / "synthetic.hwp"
    path.write_text("공개 합성 입력 식별용")
    document = execution.EvaluationDocument(
        document_id="synthetic", source_path=path, source_sha256=execution.file_digest(path),
        synthetic=True, split="development", dataset_version="synthetic-v1")
    config = execution.EvaluationConfig(
        input_config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.ON,
                                           budget=100_000, measure=len),
        model_id="synthetic-model", system_instruction="공개 합성 고정 프롬프트")
    parsed = {"status": "success", "file_type": "hwp", "result": {"blocks": [
        {"text": p["text"], "location": f"Section0/paragraph_{n+1}"}
        for n, p in enumerate(case["input"]["paragraphs"])]}}

    def parser(_path, *, deadline_at):
        assert deadline_at.tzinfo is not None
        return deepcopy(parsed)

    return document, config, MockProvider(json.dumps(_intermediate(case))), parser


@pytest.mark.parametrize("example_id", ["multiple_schedules", "conflicting_deadlines", "missing_information"])
def test_quality_reuses_one_raw_response_and_fixed_input(tmp_path, example_id):
    document, config, provider, parser = sample(tmp_path, example_id)
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    # 동일 후처리에서 B의 마감 경계 불일치는 실패로 남고 C는 결합으로 보존한다.
    assert report["status"] == ("failure" if example_id == "multiple_schedules" else "success")
    assert report["api_calls"] == len(provider.inputs) == 1
    assert provider.inputs[0]["date_candidates"] == []
    assert report["quality_response_reused"] is True
    assert report["performance_evaluation"] is False
    assert report["cost_comparison_eligible"] is False
    assert report["measurement_status"] == "synthetic_contract_check"
    assert [r["mode"] for r in report["runs"]] == list(execution.MODES)
    b, c = report["runs"][1:]
    assert c["status"] == "success"
    assert b["raw_response_sha256"] == c["raw_response_sha256"]
    assert report["pre_validation_intermediate"]
    assert all(key in report["stages_sec"] for key in ("parsing", "preprocessing", "rules", "model"))


def test_operational_runs_are_independent_and_rule_only_never_calls_model(tmp_path):
    document, config, provider, parser = sample(tmp_path)
    budget = execution.CallBudget(3)
    reports = [execution.execute_evaluation(document=document, config=config, provider=provider,
                                             parser=parser, budget=budget,
                                             phase="operational", mode=mode)
               for mode in execution.MODES]
    assert [r["api_calls"] for r in reports] == [0, 1, 1]
    assert len(provider.inputs) == 2
    assert all(r["quality_response_reused"] is False for r in reports)
    assert all(r["cost_comparison_eligible"] is True for r in reports)


def test_rule_only_skips_prompt_serialization_and_request_metering(tmp_path):
    document, config, provider, parser = sample(tmp_path)
    def fail_if_model_metered(_text):
        pytest.fail("RULE_ONLY must use local input sizing")

    config = replace(
        config,
        model_id="",
        system_instruction="",
        input_config=replace(config.input_config, measure=fail_if_model_metered),
    )
    provider.network_allowed = True
    provider.generate = lambda *_args: pytest.fail("RULE_ONLY must not call the provider")

    report = execution.execute_evaluation(
        document=document,
        config=config,
        provider=provider,
        parser=parser,
        budget=execution.CallBudget(3),
        phase="operational",
        mode="RULE_ONLY",
    )

    assert report["status"] == "success"
    assert report["api_calls"] == 0
    assert report["token_count_api_calls"] == 0
    assert report["input_adaptation_measurement_basis"] == "local_unicode_codepoints"
    assert report["runs"][0]["model_input_budget_evaluated"] is False
    assert report["runs"][0]["date_candidates"]


def test_rule_candidates_survive_model_request_budget_failure(tmp_path):
    document, config, provider, parser = sample(tmp_path)
    config = replace(
        config,
        input_config=replace(
            config.input_config,
            measure=lambda text: 100_001 if text.startswith('{"contents":') else len(text),
        ),
    )

    report = execution.execute_evaluation(
        document=document,
        config=config,
        provider=provider,
        parser=parser,
        budget=execution.CallBudget(3),
    )

    rule, gemini, hybrid = report["runs"]
    assert report["status"] == "failure"
    assert report["failed_stage"] == "model_input_budget"
    assert rule["status"] == "success"
    assert rule["date_candidates"]
    assert gemini["status"] == hybrid["status"] == "failure"
    assert provider.inputs == []


def test_model_request_uses_compact_locations_but_keeps_full_local_input():
    model_input = {
        "document_complete": True,
        "coverage": {"complete": True},
        "date_candidates": [],
        "paragraphs": [{
            "input_index": 0,
            "text": "신청 기간은 2027년 1월 1일부터 1월 31일까지",
            "source_location": {
                "locator_type": "image_region", "page": 1, "section": "일정",
                "paragraph_index": 7, "table_index": 2, "cell": "B3",
                "image_region": {"x": 100, "y": 200, "width": 300, "height": 50, "unit": "pixel"},
                "locator_text": "원본 위치 식별 정보",
            },
        }],
    }
    before = deepcopy(model_input)

    serialized = json.loads(execution._serialize_model_input(model_input))

    assert model_input == before
    assert serialized["paragraphs"][0]["input_index"] == 0
    assert serialized["paragraphs"][0]["text"] == model_input["paragraphs"][0]["text"]
    assert serialized["paragraphs"][0]["source_location"] == {
        "page": 1, "section": "일정", "table_index": 2, "cell": "B3",
    }
    assert "paragraph_index" not in serialized["paragraphs"][0]["source_location"]
    assert "image_region" not in serialized["paragraphs"][0]["source_location"]


def test_evaluation_provider_sends_same_compact_contents_that_it_measures(tmp_path, monkeypatch):
    from ai import gemini_extractor

    _, config, _, _ = sample(tmp_path)
    meter = execution.GeminiTokenMeter(config.model_id)
    meter.count_request = MagicMock(return_value=100)
    config = replace(
        config,
        execution_origin="actual",
        measurement_basis="operational_tokens",
        max_output_tokens=100,
        input_config=replace(config.input_config, measure=meter),
    )
    client = MagicMock()
    client.models.generate_content.return_value = SimpleNamespace(text='{"fields":{}}')
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    monkeypatch.setattr(gemini_extractor, "_make_client", lambda *_args: client)
    budget = execution.CallBudget(
        3, approved_cost_limit_usd=.01, pricing=synthetic_pricing(config.model_id),
    )
    model_input = {
        "document_complete": True,
        "coverage": {"complete": True},
        "date_candidates": [],
        "paragraphs": [{
            "input_index": 0, "text": "일정 문맥",
            "source_location": {
                "locator_type": "image_region", "page": 1, "paragraph_index": 7,
                "image_region": {"x": 10, "y": 10, "width": 20, "height": 10, "unit": "percent"},
            },
        }],
    }

    execution.GeminiEvaluationProvider().generate(
        model_input, config, datetime.now(timezone.utc) + execution.timedelta(seconds=30), budget,
    )

    measured_contents = meter.count_request.call_args.args[0]
    sent_contents = client.models.generate_content.call_args.kwargs["contents"]
    assert sent_contents == measured_contents
    assert "image_region" not in json.loads(sent_contents)["paragraphs"][0]["source_location"]


def test_unknown_usage_stays_unknown_and_cost_has_no_imputed_zero(tmp_path):
    document, config, provider, parser = sample(tmp_path)
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    assert report["usage_status"] == "not_available"
    pricing = {"model_id": config.model_id, "source_url": "https://example.com/synthetic-price",
               "as_of": "2026-11-27", "usd_per_million_tokens": {
                   "input_tokens": 1, "output_tokens": 2, "thinking_tokens": 2}}
    assert execution.estimate_usage_cost(report, pricing)["estimated_cost_usd"] is None
    report["attempts"][0]["usage"] = {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 20, "thinking_tokens": 5}
    assert execution.estimate_usage_cost(report, pricing)["estimated_cost_usd"] == pytest.approx(.00015)


def test_missing_review_is_rejected_before_parser_or_provider(tmp_path):
    document, config, provider, parser = sample(tmp_path)
    document = replace(document, synthetic=False)
    config = replace(config, execution_origin="actual", measurement_basis="operational_tokens",
                     versions={**config.versions, "parser_version": "synthetic-parser",
                               "ocr_version": "synthetic-ocr", "code_revision": "synthetic-code"})
    with pytest.raises(execution.EvaluationExecutionError, match="검수"):
        execution.execute_evaluation(document=document, config=config, provider=provider,
                                       parser=parser, budget=execution.CallBudget(3))
    assert provider.inputs == []


def test_timeout_and_failure_preserve_attempts_and_do_not_report_success(tmp_path):
    document, config, provider, parser = sample(tmp_path)

    def fail(_input, _config, _deadline, budget):
        budget.reserve()
        raise execution.ProviderFailure("EXECUTION_TIMEOUT", [{"status": "timeout", "usage": None}])

    provider.generate = fail
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    assert report["status"] == "timeout"
    assert report["within_service_deadline"] is False
    assert report["api_calls"] == len(report["attempts"]) == 1
    assert report["failed_stage"] == "model"
    assert [r["status"] for r in report["runs"]] == ["success", "timeout", "timeout"]


def test_budget_exhaustion_and_network_fixture_boundary(tmp_path):
    document, config, provider, parser = sample(tmp_path)
    with pytest.raises(execution.EvaluationExecutionError):
        execution.CallBudget(4).validate()
    with pytest.raises(execution.EvaluationExecutionError):
        execution.CallBudget(10, scope="full").validate()
    provider.network_allowed = True
    with pytest.raises(execution.EvaluationExecutionError):
        execution.execute_evaluation(document=document, config=config, provider=provider,
                                       parser=parser, budget=execution.CallBudget(3))


def test_report_storage_requires_private_nonlinked_path_and_never_overwrites(tmp_path, monkeypatch):
    monkeypatch.setattr(execution, "ROOT", tmp_path)
    with pytest.raises(execution.EvaluationExecutionError):
        execution.write_private_report({"raw_response": "합성"}, tmp_path / "public.json")
    root = tmp_path / "evaluation/validation_reports"
    path = root / "synthetic.json"
    execution.write_private_report({"raw_response": "합성"}, path)
    with pytest.raises(FileExistsError):
        execution.write_private_report({}, path)
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(execution.EvaluationExecutionError):
        execution.write_private_report({}, root / "link/leak.json")


def reviewed_sample(tmp_path, monkeypatch):
    document, config, provider, parser = sample(tmp_path)
    monkeypatch.setattr(execution, "ROOT", tmp_path)
    original_root = tmp_path / "evaluation/documents/originals"
    label_root = tmp_path / "evaluation/labels/ground_truth"
    original_root.mkdir(parents=True)
    label_root.mkdir(parents=True)
    source = original_root / "synthetic.hwp"
    source.write_bytes(document.source_path.read_bytes())
    label = json.loads((Path(__file__).resolve().parents[1] / "evaluation/examples/synthetic_example.json").read_text())
    label["document"].update(document_id=document.document_id,
                             local_file=source.relative_to(tmp_path).as_posix(), sha256=document.source_sha256)
    label_path = label_root / "synthetic_answer.json"
    label_path.write_text(json.dumps(label))
    review = {"artifact_kind": "human_label_review", "review_schema_version": "1.0.0",
              "document_id": document.document_id, "source_sha256": document.source_sha256,
              "label_sha256": execution.file_digest(label_path), "status": "confirmed",
              "reviewer": "합성 검수자", "reviewed_at": "2026-11-27", "items": [
                  {"item_id": item["item_id"], "field_name": name, "decision": "approved",
                   "original_item": deepcopy(item),
                   "corrected_item": None, "reviewer": "합성 검수자", "reviewed_at": "2026-11-27",
                   "scope": name + ":" + item["item_id"], "exclude": False}
                  for name, items in label["fields"].items() for item in items]}
    review_path = label_root / "synthetic_review.json"
    review_path.write_text(json.dumps(review))
    return (replace(document, source_path=source, label_path=label_path, review_path=review_path,
                    synthetic=False), replace(config, execution_origin="actual", measurement_basis="operational_tokens",
                                               versions={**config.versions, "parser_version": "synthetic-parser",
                                                         "ocr_version": "synthetic-ocr", "code_revision": "synthetic-code"}),
            provider, parser, review)


@pytest.mark.parametrize("damage", ["pending", "missing_item", "duplicate_item", "reviewer", "date",
                                    "scope", "corrected_not_applied", "label_hash", "source_changed"])
def test_actual_review_gate_requires_complete_current_human_decisions(tmp_path, monkeypatch, damage):
    document, _, _, _, review = reviewed_sample(tmp_path, monkeypatch)
    assert execution.require_reviewed_document(document)["reviewer"] == "합성 검수자"
    if damage == "pending":
        review["items"][0]["decision"] = "pending"
    elif damage == "missing_item":
        review["items"].pop()
    elif damage == "duplicate_item":
        review["items"].append(deepcopy(review["items"][0]))
    elif damage == "reviewer":
        review["reviewer"] = " "
    elif damage == "date":
        review["items"][0]["reviewed_at"] = "bad-date"
    elif damage == "scope":
        review["items"][0]["scope"] = ""
    elif damage == "corrected_not_applied":
        review["items"][0].update(decision="corrected", corrected_item={"not": "current label"})
    elif damage == "label_hash":
        review["label_sha256"] = "b" * 64
    else:
        document.source_path.write_text("변경된 합성 문서")
    document.review_path.write_text(json.dumps(review))
    with pytest.raises(execution.EvaluationExecutionError):
        execution.require_reviewed_document(document)


def test_reviewed_mock_execution_does_not_claim_actual_measurement(tmp_path, monkeypatch):
    document, config, provider, parser, _ = reviewed_sample(tmp_path, monkeypatch)
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    assert report["review"]["review_sha256"]
    assert report["performance_evaluation"] is False
    assert report["measurement_status"] == "synthetic_contract_check"


def test_parser_timeout_keeps_document_failure_without_model_call(tmp_path):
    document, config, provider, _ = sample(tmp_path)
    parser = lambda *args, **kwargs: {"status": "failure", "error": {"code": "EXECUTION_TIMEOUT"}}
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    assert report["status"] == "timeout"
    assert report["api_calls"] == 0
    assert all(r["status"] == "timeout" for r in report["runs"])


def test_native_provider_mocked_retry_preserves_failed_attempt_and_usage(tmp_path, monkeypatch):
    from ai import gemini_extractor
    from google.genai import errors

    _, config, _, _ = sample(tmp_path)
    client = MagicMock()
    usage = SimpleNamespace(prompt_token_count=100, cached_content_token_count=0,
                            candidates_token_count=20, thoughts_token_count=None, total_token_count=120)
    client.models.generate_content.side_effect = [
        errors.ServerError(503, {"error": {"message": "synthetic"}}),
        SimpleNamespace(text='{"fields":{}}', usage_metadata=usage)]
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    monkeypatch.setattr(gemini_extractor, "_make_client", lambda *_args: client)
    monkeypatch.setattr(execution.time, "sleep", lambda _: None)
    budget = execution.CallBudget(3)
    result = execution.GeminiEvaluationProvider().generate(
        {"paragraphs": []}, config, datetime.now(timezone.utc) + execution.timedelta(seconds=180), budget)
    assert budget.spent_calls == len(result["attempts"]) == 2
    assert result["attempts"][0]["usage"] is None
    assert result["attempts"][0]["retry_wait_sec"] == 1
    assert result["attempts"][1]["usage"]["thinking_tokens"] is None
    assert client.models.generate_content.call_count == 2


def test_estimate_projection_keeps_missing_usage_and_separate_operational_origin(tmp_path):
    document, config, provider, parser = sample(tmp_path)
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    pricing = {"model_id": config.model_id, "source_url": "https://example.com/synthetic-price",
               "as_of": "2026-11-27", "usd_per_million_tokens": {
                   "input_tokens": 1, "output_tokens": 2, "thinking_tokens": 2}}
    cost = execution.estimate_usage_cost(report, pricing)
    assert cost["comparison_eligible"] is False
    assert execution.project_evaluation_cost([cost], 30)["projected_cost_usd"] is None
    planned = execution.project_evaluation_cost([{"estimated_cost_usd": .01}], 30)
    assert planned["projected_cost_usd"] == pytest.approx(.3)
    assert planned["authorization"] == "user_cost_limit_required"


def synthetic_pricing(model_id):
    return {"model_id": model_id, "source_url": "https://example.com/synthetic-price",
            "as_of": "2026-11-28", "usd_per_million_tokens": {
                "input_tokens": 1, "output_tokens": 2, "thinking_tokens": 2}}


def test_invalid_observed_usage_keeps_raw_response_and_attempt_record(tmp_path):
    document, config, provider, parser = sample(tmp_path)
    provider.usage = {"input_tokens": -1, "cached_input_tokens": 0, "output_tokens": 20,
                      "thinking_tokens": 0, "total_tokens": 19}
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    assert report["status"] == "failure"
    assert report["raw_response"] == provider.raw
    assert report["api_calls"] == len(report["attempts"]) == 1
    assert report["attempts"][0]["usage"]["input_tokens"] == -1
    assert report["usage_status"] == report["usage_contract_status"] == "invalid"
    assert execution.estimate_usage_cost(report, synthetic_pricing(config.model_id))["estimated_cost_usd"] is None


@pytest.mark.parametrize("calls", [0, 2])
def test_missing_or_extra_call_observations_cannot_be_priced_as_complete(tmp_path, calls):
    document, config, provider, parser = sample(tmp_path)
    provider.usage = {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 5,
                      "thinking_tokens": 0, "total_tokens": 105}
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    report["api_calls"] = calls
    result = execution.estimate_usage_cost(report, synthetic_pricing(config.model_id))
    assert result["estimated_cost_usd"] is None
    assert result["attempt_count_mismatch"] is True
    assert result["missing_usage_attempts"] == max(0, calls - 1)


def test_unverified_cannot_be_approved_as_actual_gold(tmp_path, monkeypatch):
    document, _, _, _, review = reviewed_sample(tmp_path, monkeypatch)
    label = json.loads(document.label_path.read_text())
    label["schema_version"] = "1.1.0"
    item = label["fields"]["eligibility_conditions"][0]
    item.update(item_status="unverified", source_value=None, normalized_value=None, evidence_quote=None,
                review_required=True, review_reasons=["incomplete_coverage"], review_note="합성 미확인")
    item["source_location"] = {k: None for k in item["source_location"]}
    item["source_location"]["locator_type"] = "document_scope"
    document.label_path.write_text(json.dumps(label))
    review["label_sha256"] = execution.file_digest(document.label_path)
    review["items"][0]["original_item"] = deepcopy(item)
    document.review_path.write_text(json.dumps(review))
    with pytest.raises(execution.EvaluationExecutionError, match="unverified"):
        execution.require_reviewed_document(document)


@pytest.mark.parametrize("code", ["SERVER_ERROR", "MISSING_API_KEY", "CALL_BUDGET_EXCEEDED"])
def test_provider_failure_symbolic_code_is_retained_without_exception_text(tmp_path, code):
    document, config, provider, parser = sample(tmp_path)

    def fail(*_args):
        raise execution.ProviderFailure(code, [])

    provider.generate = fail
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    assert report["error_code"] == code
    assert "message" not in report


@pytest.mark.parametrize("raw", ['{"fields":{}, "nonstandard": NaN}',
                                 '{"fields":{}, "fields":{}}',
                                 '{"fields":{}, "large_number":1e9999}'])
def test_nonstandard_or_duplicate_json_is_rejected_after_preserving_raw(tmp_path, raw):
    document, config, provider, parser = sample(tmp_path)
    provider.raw = raw
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    assert report["status"] == "failure"
    assert report["failed_stage"] == "response_parsing"
    assert report["error_code"] == "INVALID_JSON"
    assert report["raw_response"] == raw
    assert "pre_validation_intermediate" not in report
    # 비표준 토큰은 원시 문자열 안에만 있어 엄격 JSON 보고서로 저장할 수 있다.
    json.dumps(report, allow_nan=False)


def test_serialized_whole_request_budget_is_checked_before_any_call(tmp_path):
    document, config, provider, parser = sample(tmp_path)
    measure = lambda text: 100_001 if text.startswith('{"contents":') else len(text)
    config = replace(config, input_config=replace(config.input_config, measure=measure))
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    assert report["status"] == "failure"
    assert report["failed_stage"] == "model_input_budget"
    assert report["model_request_measured_size"] == 100_001
    assert report["api_calls"] == 0
    assert provider.inputs == []


def test_required_runtime_version_keys_cannot_be_replaced_by_arbitrary_metadata(tmp_path):
    _, config, _, _ = sample(tmp_path)
    with pytest.raises(execution.EvaluationExecutionError, match="버전"):
        replace(config, versions={"custom": "1"}).validate()


def test_token_meter_counts_same_model_instruction_and_caches_without_exposing_text(monkeypatch):
    from ai import gemini_extractor
    client = MagicMock()
    client.models.count_tokens.return_value = SimpleNamespace(total_tokens=42)
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    monkeypatch.setattr(gemini_extractor, "_make_client", lambda *_args: client)
    meter = execution.GeminiTokenMeter("synthetic-model")
    assert meter.count_request("synthetic body", "synthetic instruction") == 42
    assert meter.count_request("synthetic body", "synthetic instruction") == 42
    assert meter.calls == client.models.count_tokens.call_count == 1
    request = client.models.count_tokens.call_args.kwargs
    assert request["model"] == "synthetic-model"
    assert request["contents"] == "synthetic body"
    assert request["config"].http_options.extra_body["contents"] == []
    body = request["config"].http_options.extra_body["generateContentRequest"]
    assert body["model"] == "models/synthetic-model"
    assert body["systemInstruction"]["parts"][0]["text"] == "synthetic instruction"
    assert body["contents"][0]["parts"][0]["text"] == "synthetic body"
    assert client.close.call_count == 1
    assert "synthetic body" not in str(meter.cache)


def test_monetary_reservation_is_not_released_and_blocks_next_attempt():
    budget = execution.CallBudget(3, approved_cost_limit_usd=.03)
    budget.reserve(.02)
    with pytest.raises(execution.EvaluationExecutionError, match="비용"):
        budget.reserve(.02)
    assert budget.spent_calls == 1
    assert budget.reserved_cost_usd == pytest.approx(.02)
    for invalid in (-1, float("nan"), True):
        with pytest.raises(execution.EvaluationExecutionError):
            budget.reserve(invalid)


def test_actual_provider_requires_approved_cost_before_token_network(tmp_path, monkeypatch):
    from ai import gemini_extractor
    _, config, _, _ = sample(tmp_path)
    config = replace(config, execution_origin="actual")
    client = MagicMock()
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    monkeypatch.setattr(gemini_extractor, "_make_client", lambda *_args: client)
    with pytest.raises(execution.EvaluationExecutionError, match="비용"):
        execution.GeminiEvaluationProvider().generate(
            {}, config, datetime.now(timezone.utc) + execution.timedelta(seconds=180), execution.CallBudget(3))
    client.models.count_tokens.assert_not_called()
    client.models.generate_content.assert_not_called()


def test_actual_retry_cannot_exceed_reserved_monetary_cap(tmp_path, monkeypatch):
    from ai import gemini_extractor
    from google.genai import errors
    _, config, _, _ = sample(tmp_path)
    meter = execution.GeminiTokenMeter(config.model_id)
    meter.count_request = MagicMock(return_value=100)
    config = replace(config, execution_origin="actual", max_output_tokens=100,
                     input_config=replace(config.input_config, measure=meter))
    budget = execution.CallBudget(3, approved_cost_limit_usd=.0006,
                                  pricing=synthetic_pricing(config.model_id))
    client = MagicMock()
    client.models.generate_content.side_effect = errors.ServerError(503, {"error": {"message": "synthetic"}})
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    monkeypatch.setattr(gemini_extractor, "_make_client", lambda *_args: client)
    monkeypatch.setattr(execution.time, "sleep", lambda _: None)
    with pytest.raises(execution.ProviderFailure) as error:
        execution.GeminiEvaluationProvider().generate(
            {"paragraphs": []}, config, datetime.now(timezone.utc) + execution.timedelta(seconds=180), budget)
    assert error.value.code == "CALL_OR_COST_BUDGET_EXCEEDED"
    assert len(error.value.attempts) == budget.spent_calls == 1
    assert budget.reserved_cost_usd == pytest.approx(.0005)
    assert client.models.generate_content.call_count == 1
    assert client.models.generate_content.call_args.kwargs["config"].max_output_tokens == 100
    assert error.value.attempts[0]["usage"] is None


def test_pre_validation_snapshot_survives_validation_failure(tmp_path, monkeypatch):
    document, config, provider, parser = sample(tmp_path)
    def fail(*_args, **_kwargs):
        raise ValueError("synthetic validation failure")
    monkeypatch.setattr(execution, "validate_grounding", fail)
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
                                          parser=parser, budget=execution.CallBudget(3))
    assert {x["mode"] for x in report["pre_validation_runs"]} == {"GEMINI_ONLY", "HYBRID"}
    assert all(x["response"] and x["document_input"] for x in report["pre_validation_runs"])
    assert all(x["status"] == "failure" for x in report["runs"] if x["mode"] != "RULE_ONLY")


def test_hybrid_v1_capture_precedes_final_grounding_validation(tmp_path, monkeypatch):
    from ai import extraction_merger

    document, config, provider, parser = sample(tmp_path)
    parsed = parser(str(document.source_path), deadline_at=datetime.now(timezone.utc))
    common = execution.build_common_document(parsed)
    adapted = execution.adapt_extraction_input(
        common, document_id=document.document_id, config=config.input_config,
    )
    intermediate = json.loads(provider.raw)
    events = []

    monkeypatch.setattr(
        extraction_merger,
        "validate_grounding",
        lambda *_args, **_kwargs: events.append("merge_grounding"),
    )
    monkeypatch.setattr(
        execution,
        "validate_grounding",
        lambda *_args, **_kwargs: events.append("final_grounding"),
    )

    execution._postprocess(
        intermediate,
        adapted,
        "HYBRID",
        lambda _response, trace: events.append(("v1_capture", trace["validation"])),
    )

    assert events == [("v1_capture", "deferred"), "final_grounding"]


def test_meter_native_sdk_serializes_complete_request_without_vertex_only_argument(monkeypatch):
    import httpx
    from google import genai
    from google.genai import types
    from ai import gemini_extractor
    captured = []
    def handle(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"totalTokens": 42})
    client = genai.Client(api_key="synthetic-key", http_options=types.HttpOptions(
        httpx_client=httpx.Client(transport=httpx.MockTransport(handle))))
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    monkeypatch.setattr(gemini_extractor, "_make_client", lambda *_args: client)
    meter = execution.GeminiTokenMeter("synthetic-model", max_requests=1)
    assert meter.count_request("body", "instruction") == 42
    assert captured[0]["contents"] == []
    assert captured[0]["generateContentRequest"] == {
        "model": "models/synthetic-model", "contents": [{"role": "user", "parts": [{"text": "body"}]}],
        "systemInstruction": {"parts": [{"text": "instruction"}]}}
    assert meter.request_count == 1
    assert meter.count_request("body", "instruction") == 42
    with pytest.raises(execution.EvaluationExecutionError, match="상한"):
        meter("different input")


def test_actual_execution_rejects_unapproved_price_before_parser_or_count_tokens(tmp_path, monkeypatch):
    document, config, _, _, _ = reviewed_sample(tmp_path, monkeypatch)
    meter = execution.GeminiTokenMeter(config.model_id)
    meter.count_request = MagicMock(return_value=10)
    config = replace(config, input_config=replace(config.input_config, measure=meter))
    parser = MagicMock()
    with pytest.raises(execution.EvaluationExecutionError, match="비용"):
        execution.execute_evaluation(document=document, config=config,
            provider=execution.GeminiEvaluationProvider(), budget=execution.CallBudget(3), parser=parser)
    parser.assert_not_called()
    meter.count_request.assert_not_called()


def test_token_meter_quota_stops_and_checkpoints_attempt_before_network(monkeypatch):
    from ai import gemini_extractor
    from google.genai import errors
    events = []
    client = MagicMock()
    def count(**_kwargs):
        events.append("sdk")
        raise errors.ClientError(429, {"error":{"details":[
            {"@type":"type.googleapis.com/google.rpc.RetryInfo","retryDelay":"12.5s"}]}})
    client.models.count_tokens.side_effect = count
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    monkeypatch.setattr(gemini_extractor, "_make_client", lambda *_: client)
    meter = execution.GeminiTokenMeter("synthetic-model", on_request=lambda obj: events.append(obj.calls))
    with pytest.raises(execution.ProviderFailure) as caught:
        meter("synthetic body")
    assert events == [1, "sdk"]
    assert caught.value.code == "FREE_QUOTA_EXHAUSTED"
    assert caught.value.retry_after_sec == 12.5
    assert meter.calls == client.models.count_tokens.call_count == 1
    assert meter.cache == {}


def test_generation_quota_never_retries_and_preserves_reserved_attempt(tmp_path, monkeypatch):
    from ai import gemini_extractor
    from google.genai import errors
    _, config, _, _ = sample(tmp_path)
    events = []
    client = MagicMock()
    def generate(**_kwargs):
        events.append("sdk")
        raise errors.ClientError(429, {"error":{"message":"synthetic quota"}})
    client.models.generate_content.side_effect = generate
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    monkeypatch.setattr(gemini_extractor, "_make_client", lambda *_: client)
    budget = execution.CallBudget(3, on_reserve=lambda obj: events.append(obj.spent_calls))
    with pytest.raises(execution.ProviderFailure) as caught:
        execution.GeminiEvaluationProvider().generate(
            {}, config, datetime.now(timezone.utc) + execution.timedelta(seconds=180), budget)
    assert events == [1, "sdk"]
    assert caught.value.code == "FREE_QUOTA_EXHAUSTED"
    assert caught.value.retry_after_sec is None
    assert client.models.generate_content.call_count == budget.spent_calls == 1
    assert len(caught.value.attempts) == 1
    assert caught.value.attempts[0]["status"] == "quota_exhausted"
    assert caught.value.attempts[0]["usage"] is None


def test_quota_failure_report_is_explicit_without_inventing_usage(tmp_path):
    document, config, provider, parser = sample(tmp_path)
    def generate(*_args):
        raise execution.ProviderFailure("FREE_QUOTA_EXHAUSTED", [], 20.0)
    provider.generate = generate
    report = execution.execute_evaluation(document=document, config=config, provider=provider,
        parser=parser, budget=execution.CallBudget(3))
    assert report["error_code"] == "FREE_QUOTA_EXHAUSTED"
    assert report["quota_exhausted"] is True and report["retry_after_sec"] == 20.0
    assert report["api_calls"] == 0 and report["usage_status"] == "not_available"
