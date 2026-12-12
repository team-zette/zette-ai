"""검수된 평가 문서의 동일 응답 품질 비교와 별도 운영 실행·계측.

실제 입력·응답·추적을 반환하므로 보고서는 비공개 경로에서만 관리한다.
합성/모의 실행은 실제 모델 성능 측정으로 표시하지 않는다.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable
from uuid import uuid4

from ai.extraction_errors import ExecutionTimeoutError
from ai.extraction_merger import merge_extraction
from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.extraction_validator import validate_cross_field_consistency, validate_grounding
from ai.gemini_extractor import validate_extraction_result
from ai.versions import ANALYSIS_VERSION
from extraction import ExtractionInputConfig, adapt_extraction_input
from extraction.input_adapter import restore_extraction_sources
from extraction.merge_policy import DateCandidatePolicy
from parser.document_parser import parse_document
from preprocessing import build_common_document


ROOT = Path(__file__).resolve().parents[1]
VERSION = "evaluation-execution-1.0.0"
MODES = ("RULE_ONLY", "GEMINI_ONLY", "HYBRID")
GENERATION_SETTINGS = {"response_mime_type": "application/json", "temperature": 0}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _serialize_model_input(model_input: dict[str, Any]) -> str:
    """Serialize the compact API projection while retaining full local evidence."""
    from ai.gemini_input import serialize_gemini_input

    paragraphs = model_input.get("paragraphs")
    adapted = (
        isinstance(paragraphs, list)
        and all(isinstance(item, dict) and "input_index" in item for item in paragraphs)
        and isinstance(model_input.get("date_candidates"), list)
    )
    return serialize_gemini_input(model_input, adapted=adapted, mode="compact")


class EvaluationExecutionError(ValueError):
    """실행 전 평가 계약 위반. 원문·비밀값을 예외에 넣지 않는다."""


class InvalidModelJSON(ValueError):
    code = "INVALID_JSON"


def _strict_json(text: str) -> Any:
    def reject_constant(_value):
        raise InvalidModelJSON("표준 JSON 숫자가 아닙니다.")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise InvalidModelJSON("유한 범위를 벗어난 JSON 숫자입니다.")
        return number

    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise InvalidModelJSON("JSON 객체 키가 중복됩니다.")
            result[key] = value
        return result

    try:
        return json.loads(text, parse_constant=reject_constant, parse_float=finite_float,
                          object_pairs_hook=object_pairs)
    except (ValueError, TypeError):
        raise InvalidModelJSON("모델 응답이 표준 JSON이 아닙니다.") from None


@dataclass(frozen=True)
class EvaluationDocument:
    document_id: str
    source_path: Path
    source_sha256: str
    label_path: Path | None = None
    review_path: Path | None = None
    split: str = "unconfirmed"
    dataset_version: str = ""
    synthetic: bool = False


@dataclass(frozen=True)
class EvaluationConfig:
    input_config: ExtractionInputConfig
    model_id: str
    system_instruction: str
    execution_origin: str = "synthetic"
    measurement_basis: str = "test_unicode_codepoints"
    timeout_sec: float = 180.0
    max_attempts: int = 3
    max_output_tokens: int = 16384
    versions: dict[str, str] = field(default_factory=lambda: {
        "analysis_version": ANALYSIS_VERSION, "prompt_version": "v1",
        "preprocessing_version": "0.1.0", "rule_version": "date-rules-v1",
        "parser_version": "repository-checkout", "result_schema_version": "1.1.0",
        "ocr_version": "runtime-not-measured", "code_revision": "not-measured",
    })

    def validate(self, *, require_model: bool = True) -> None:
        if self.execution_origin not in {"synthetic", "actual"}:
            raise EvaluationExecutionError("실행 출처가 잘못되었습니다.")
        if require_model and (not isinstance(self.model_id, str) or not self.model_id.strip()):
            raise EvaluationExecutionError("명시적 모델 ID가 필요합니다.")
        if require_model and (not self.system_instruction or not isinstance(self.system_instruction, str)):
            raise EvaluationExecutionError("고정 프롬프트가 필요합니다.")
        if (type(self.timeout_sec) not in {int, float} or not math.isfinite(self.timeout_sec)
                or not 0 < self.timeout_sec <= 180):
            raise EvaluationExecutionError("전체 제한은 0초 초과 180초 이하여야 합니다.")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 3:
            raise EvaluationExecutionError("시도 수는 기존 범위 1~3 안에서 고정해야 합니다.")
        if type(self.max_output_tokens) is not int or not 1 <= self.max_output_tokens <= 65536:
            raise EvaluationExecutionError("출력 토큰 상한은 1~65536이어야 합니다.")
        required_versions = {"analysis_version", "prompt_version", "preprocessing_version", "rule_version",
                             "parser_version", "ocr_version", "code_revision", "result_schema_version"}
        if (not required_versions <= set(self.versions)
                or any(not isinstance(v, str) or not v.strip() for v in self.versions.values())):
            raise EvaluationExecutionError("실행 버전이 필요합니다.")
        if self.execution_origin == "actual" and any(self.versions[key] in {
            "repository-checkout", "runtime-not-measured", "not-measured"
        } for key in ("parser_version", "ocr_version", "code_revision")):
            raise EvaluationExecutionError("실제 파서·OCR·코드 버전을 고정해야 합니다.")
        if (type(self.input_config.budget) is not int or self.input_config.budget <= 0
                or not callable(self.input_config.measure)):
            raise EvaluationExecutionError("입력 구성에는 로컬 예산과 계측기가 필요합니다.")
        if require_model and self.execution_origin == "actual" and self.measurement_basis != "operational_tokens":
            raise EvaluationExecutionError("실제 실행은 운영 토큰 계측 기준이 필요합니다.")
        if require_model and self.execution_origin == "synthetic" and self.measurement_basis != "test_unicode_codepoints":
            raise EvaluationExecutionError("합성 계측을 운영 토큰으로 표시할 수 없습니다.")


@dataclass
class CallBudget:
    """한 파일럿/배치가 공유하는 호출 수 상한. 전송 시도 전에 차감한다."""

    max_calls: int
    scope: str = "pilot"
    full_evaluation_authorized: bool = False
    approved_cost_limit_usd: float | None = None
    spent_calls: int = 0
    pricing: dict[str, Any] | None = None
    reserved_cost_usd: float = 0.0
    on_reserve: Callable[[Any], None] | None = field(default=None, repr=False, compare=False)

    def validate(self) -> None:
        if type(self.max_calls) is not int or self.max_calls < 1:
            raise EvaluationExecutionError("호출 수 상한이 필요합니다.")
        if self.scope not in {"pilot", "full"}:
            raise EvaluationExecutionError("호출 범위가 잘못되었습니다.")
        if self.scope == "full" and self.full_evaluation_authorized is not True:
            raise EvaluationExecutionError("전체 평가에는 사용자 비용 한도 승인이 필요합니다.")
        if self.scope == "full" and (
            type(self.approved_cost_limit_usd) not in {int, float}
            or not math.isfinite(self.approved_cost_limit_usd) or self.approved_cost_limit_usd <= 0
        ):
            raise EvaluationExecutionError("전체 평가의 승인된 비용 한도를 기록해야 합니다.")
        if self.scope == "pilot" and self.max_calls > 3:
            raise EvaluationExecutionError("소규모 파일럿은 호출 시도 3회 이내입니다.")
        if type(self.spent_calls) is not int or not 0 <= self.spent_calls <= self.max_calls:
            raise EvaluationExecutionError("사용한 호출 수가 잘못되었습니다.")
        if (type(self.reserved_cost_usd) not in {int, float}
                or not math.isfinite(self.reserved_cost_usd) or self.reserved_cost_usd < 0):
            raise EvaluationExecutionError("예약 비용 집계가 유효하지 않습니다.")

    def reserve(self, cost_usd: float = 0.0) -> None:
        self.validate()
        if self.spent_calls >= self.max_calls:
            raise EvaluationExecutionError("승인된 호출 수 상한에 도달했습니다.")
        if (type(cost_usd) not in {int, float} or not math.isfinite(cost_usd) or cost_usd < 0):
            raise EvaluationExecutionError("예약 비용은 유한한 음이 아닌 수여야 합니다.")
        if cost_usd and (type(self.approved_cost_limit_usd) not in {int, float}
                         or not math.isfinite(self.approved_cost_limit_usd)
                         or self.reserved_cost_usd + cost_usd > self.approved_cost_limit_usd):
            raise EvaluationExecutionError("승인된 비용 상한에 도달했습니다.")
        self.spent_calls += 1
        # 실패·시간초과의 과금 여부를 추정하지 않으며 예약액을 돌려주지 않는다.
        self.reserved_cost_usd += cost_usd
        if self.on_reserve is not None:
            self.on_reserve(self)


def _private_path(path: Path, root: Path) -> None:
    if (not path.resolve().is_relative_to(root.resolve())
            or any(p.is_symlink() for p in (path, *path.parents))):
        raise EvaluationExecutionError("평가 파일이 비공개 저장 경계를 벗어납니다.")


def _review_date(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        if "T" in value:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def require_reviewed_document(document: EvaluationDocument) -> dict[str, Any]:
    """현재 원본·라벨 해시와 항목 전체의 사람이 입력한 검수 기록을 검사한다."""
    original_root = ROOT / "evaluation/documents/originals"
    label_root = ROOT / "evaluation/labels/ground_truth"
    if document.label_path is None or document.review_path is None:
        raise EvaluationExecutionError("실제 실행에는 정답·사람 검수 기록이 필요합니다.")
    if (document.label_path.name != f"{document.document_id}_answer.json"
            or document.review_path.name != f"{document.document_id}_review.json"):
        raise EvaluationExecutionError("정답·검수 파일명이 문서 ID와 다릅니다.")
    for path, root in ((document.source_path, original_root),
                       (document.label_path, label_root), (document.review_path, label_root)):
        _private_path(path, root)
    if document.split not in {"development", "validation"} or not document.dataset_version:
        raise EvaluationExecutionError("확정된 개발/검증 분할과 데이터 버전이 필요합니다.")
    try:
        label = _strict_json(document.label_path.read_text())
        review = _strict_json(document.review_path.read_text())
        source_hash, label_hash = file_digest(document.source_path), file_digest(document.label_path)
    except (OSError, ValueError):
        raise EvaluationExecutionError("비공개 평가 파일을 확인할 수 없습니다.") from None
    from evaluation.extraction_metrics import _validator
    from evaluation.validators.validation_helpers import lint_answer

    if not isinstance(label, dict) or not isinstance(review, dict):
        raise EvaluationExecutionError("정답·검수 파일은 객체여야 합니다.")
    version = label.get("schema_version")
    if (version not in {"1.0.0", "1.1.0"}
            or not _validator(version, include_document=True).is_valid(label)
            or lint_answer(label, enforce_current_contract=version == "1.1.0")):
        raise EvaluationExecutionError("실제 정답의 스키마·의미 검증이 실패했습니다.")
    if (source_hash != document.source_sha256 or label["document"].get("sha256") != source_hash
            or label["document"].get("document_id") != document.document_id
            or label["document"].get("local_file") != document.source_path.relative_to(ROOT).as_posix()):
        raise EvaluationExecutionError("원본·정답 참조가 다릅니다.")
    required = {
        "artifact_kind": "human_label_review", "review_schema_version": "1.0.0",
        "document_id": document.document_id, "source_sha256": source_hash,
        "label_sha256": label_hash, "status": "confirmed",
    }
    if any(review.get(k) != v for k, v in required.items()):
        raise EvaluationExecutionError("현재 해시에 대한 사람 검수 확정 기록이 필요합니다.")
    if (not isinstance(review.get("reviewer"), str) or not review["reviewer"].strip()
            or not _review_date(review.get("reviewed_at"))):
        raise EvaluationExecutionError("최종 검수자·검수일이 필요합니다.")
    gold = {(field, item["item_id"]): item for field, items in label["fields"].items() for item in items}
    if any(item["item_status"] == "unverified" for item in gold.values()):
        raise EvaluationExecutionError("unverified 항목은 확정 정답이 될 수 없습니다.")
    checked = review.get("items")
    if not isinstance(checked, list) or any(not isinstance(item, dict) for item in checked):
        raise EvaluationExecutionError("항목별 검수 기록이 필요합니다.")
    keys = [(i.get("field_name"), i.get("item_id")) for i in checked]
    if len(keys) != len(set(keys)) or set(keys) != set(gold):
        raise EvaluationExecutionError("검수 항목이 누락되거나 중복됩니다.")
    for item, key in zip(checked, keys):
        if (item.get("decision") not in {"approved", "corrected"} or item.get("exclude") is not False
                or not isinstance(item.get("reviewer"), str) or not item["reviewer"].strip()
                or not _review_date(item.get("reviewed_at"))
                or not isinstance(item.get("scope"), str) or not item["scope"].strip()):
            raise EvaluationExecutionError("모든 항목의 최종 사람 판정·범위가 필요합니다.")
        if item["decision"] == "corrected" and item.get("corrected_item") != gold[key]:
            raise EvaluationExecutionError("사람 수정안이 현재 정답에 반영되지 않았습니다.")
        if item["decision"] == "approved" and item.get("original_item") != gold[key]:
            raise EvaluationExecutionError("승인한 원본 항목과 현재 정답이 다릅니다.")
    for field in FIELDS:
        scopes = [item["scope"] for item in checked if item["field_name"] == field]
        if len(scopes) != len(set(scopes)):
            raise EvaluationExecutionError("같은 필드의 평가 범위가 중복됩니다.")
    return {"source_sha256": source_hash, "label_sha256": label_hash,
            "review_sha256": file_digest(document.review_path),
            "reviewer": review["reviewer"], "reviewed_at": review["reviewed_at"]}


class ProviderFailure(RuntimeError):
    def __init__(self, code: str, attempts: list[dict], retry_after_sec: float | None = None):
        super().__init__(code)
        self.code, self.attempts = code, attempts
        self.retry_after_sec = retry_after_sec


def _quota_retry_after(error: Exception) -> float | None:
    """구조화 RetryInfo의 지연만 허용하며 공급자 오류 원문은 저장하지 않는다."""
    body = getattr(error, "response_json", None) or getattr(error, "details", {})
    if not isinstance(body, dict):
        return None
    payload = body.get("error", body)
    if not isinstance(payload, dict):
        return None
    details = payload.get("details", [])
    if not isinstance(details, list):
        return None
    for detail in details:
        if (isinstance(detail, dict) and str(detail.get("@type", "")).endswith("RetryInfo")
                and isinstance(detail.get("retryDelay"), str)):
            delay = detail["retryDelay"]
            try:
                value = float(delay[:-1]) if delay.endswith("s") else float("nan")
            except ValueError:
                continue
            if math.isfinite(value) and 0 <= value <= 86400:
                return value
    return None


class GeminiTokenMeter:
    """같은 명시적 모델의 count_tokens API 계측. 원문은 로그에 남기지 않는다."""

    def __init__(self, model_id: str, timeout_sec: float = 10.0, max_requests: int = 200,
                 on_request: Callable[[Any], None] | None = None):
        if type(max_requests) is not int or max_requests < 1:
            raise EvaluationExecutionError("토큰 계측 호출 상한이 필요합니다.")
        self.model_id = model_id
        self.timeout_sec = timeout_sec
        self.max_requests = max_requests
        self.on_request = on_request
        self.cache: dict[str, int] = {}
        self.calls = 0

    @property
    def request_count(self) -> int:
        return self.calls

    def __call__(self, text: str) -> int:
        return self.count_request(text)

    def count_request(self, contents: str, system_instruction: str | None = None) -> int:
        from ai import gemini_extractor as gemini
        from google.genai import errors, types
        key = digest([contents, system_instruction])
        if key in self.cache:
            return self.cache[key]
        if self.calls >= self.max_requests:
            raise EvaluationExecutionError("토큰 계측 호출 상한에 도달했습니다.")
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise EvaluationExecutionError("토큰 계측 API 키가 없습니다.")
        client = gemini._make_client(api_key, self.timeout_sec)
        try:
            self.calls += 1
            if self.on_request is not None:
                self.on_request(self)
            if system_instruction is None:
                response = client.models.count_tokens(model=self.model_id, contents=contents)
            else:
                # Developer API SDK의 system_instruction 인자는 Vertex 전용이다.
                # 공개 HttpOptions 확장으로 REST generateContentRequest를 전달한다.
                request = {"model": "models/" + self.model_id.removeprefix("models/"),
                           "contents": [{"role": "user", "parts": [{"text": contents}]}],
                           "systemInstruction": {"parts": [{"text": system_instruction}]}}
                response = client.models.count_tokens(
                    model=self.model_id, contents=contents,
                    config=types.CountTokensConfig(http_options=types.HttpOptions(
                        extra_body={"contents": [], "generateContentRequest": request})))
            value = response.total_tokens
            if type(value) is not int or value < 0:
                raise EvaluationExecutionError("실제 토큰 계측값이 유효하지 않습니다.")
            self.cache[key] = value
            return value
        except errors.ClientError as error:
            if error.code == 429:
                raise ProviderFailure("FREE_QUOTA_EXHAUSTED", [], _quota_retry_after(error)) from None
            raise
        finally:
            client.close()


def maximum_attempt_cost(config: EvaluationConfig, budget: CallBudget,
                         input_tokens: int) -> float:
    """캐시 할인을 가정하지 않는 시도당 보수적 예약액. 실제 비용과 별도다."""
    pricing = budget.pricing or {}
    rates = pricing.get("usd_per_million_tokens", {})
    if (pricing.get("model_id") != config.model_id or not pricing.get("source_url")
            or not pricing.get("as_of")
            or type(budget.approved_cost_limit_usd) not in {int, float}
            or not math.isfinite(budget.approved_cost_limit_usd)
            or budget.approved_cost_limit_usd <= 0
            or any(type(rates.get(k)) not in {int, float} or not math.isfinite(rates[k])
                   or rates[k] < 0 for k in ("input_tokens", "output_tokens", "thinking_tokens"))):
        raise EvaluationExecutionError("실제 실행에는 모델 요금 근거와 승인된 비용 한도가 필요합니다.")
    # 출력 상한을 후보/생각 각각에 적용해 더 보수적으로 예약한다.
    return (input_tokens * rates["input_tokens"] + config.max_output_tokens *
            (rates["output_tokens"] + rates["thinking_tokens"])) / 1_000_000


class GeminiEvaluationProvider:
    """평가 전용 원시 응답 공급자. 운영 성공 경로·디버그 저장을 호출하지 않는다."""

    network_allowed = True

    def generate(self, model_input: dict, config: EvaluationConfig, deadline: datetime,
                 budget: CallBudget) -> dict:
        from ai import gemini_extractor as gemini
        from google.genai import errors, types

        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise ProviderFailure("MISSING_API_KEY", [])
        model_contents = _serialize_model_input(model_input)
        reserve_cost = 0.0
        exact_input_tokens = None
        if config.execution_origin == "actual":
            # 가격/승인 검사를 먼저 수행해 미승인 계측 네트워크도 차단한다.
            maximum_attempt_cost(config, budget, 0)
            meter = config.input_config.measure
            if not isinstance(meter, GeminiTokenMeter) or meter.model_id != config.model_id:
                raise EvaluationExecutionError("실제 공급자에는 동일 모델의 토큰 계측기가 필요합니다.")
            exact_input_tokens = meter.count_request(model_contents,
                                                    config.system_instruction)
            if exact_input_tokens > config.input_config.budget:
                raise EvaluationExecutionError("실제 모델 요청이 토큰 예산을 초과합니다.")
            reserve_cost = maximum_attempt_cost(config, budget, exact_input_tokens)
        attempts = []
        for index in range(config.max_attempts):
            left = (deadline - datetime.now(timezone.utc)).total_seconds()
            if left <= 0:
                raise ProviderFailure("EXECUTION_TIMEOUT", attempts)
            started = time.perf_counter()
            attempt = {"status": "started", "raw_response": None, "usage": None}
            client = None
            try:
                client = gemini._make_client(api_key, left)
                try:
                    budget.reserve(reserve_cost)
                except EvaluationExecutionError:
                    raise ProviderFailure("CALL_OR_COST_BUDGET_EXCEEDED", attempts) from None
                attempt.update(reserved_cost_usd=reserve_cost, exact_input_tokens=exact_input_tokens)
                attempts.append(attempt)
                response = client.models.generate_content(
                    model=config.model_id, contents=model_contents,
                    config=types.GenerateContentConfig(system_instruction=config.system_instruction,
                                                       max_output_tokens=config.max_output_tokens,
                                                       candidate_count=1,
                                                       automatic_continuation=False,
                                                       automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                                                       **GENERATION_SETTINGS))
                attempt["raw_response"] = response.text
                usage = getattr(response, "usage_metadata", None)
                attempt["usage"] = {
                    "input_tokens": getattr(usage, "prompt_token_count", None),
                    "cached_input_tokens": getattr(usage, "cached_content_token_count", None),
                    "output_tokens": getattr(usage, "candidates_token_count", None),
                    "thinking_tokens": getattr(usage, "thoughts_token_count", None),
                    "total_tokens": getattr(usage, "total_token_count", None),
                } if usage is not None else None
                attempt["status"] = "success"
                return {"raw_response": response.text, "attempts": attempts}
            except errors.ServerError:
                attempt["status"] = "server_error"
                attempt["duration_sec"] = time.perf_counter() - started
                wait = 2 ** index
                if index + 1 >= config.max_attempts:
                    raise ProviderFailure("SERVER_ERROR", attempts) from None
                if (deadline - datetime.now(timezone.utc)).total_seconds() <= wait:
                    raise ProviderFailure("EXECUTION_TIMEOUT", attempts) from None
                attempt["retry_wait_sec"] = wait
                time.sleep(wait)
            except errors.ClientError as error:
                if error.code == 429:
                    attempt["status"] = "quota_exhausted"
                    attempt["retry_after_sec"] = _quota_retry_after(error)
                    raise ProviderFailure("FREE_QUOTA_EXHAUSTED", attempts,
                                          attempt["retry_after_sec"]) from None
                attempt["status"] = "failure"
                raise ProviderFailure("INFERENCE_FAILED", attempts) from None
            except ProviderFailure:
                raise
            except gemini._TIMEOUT_ERRORS:
                attempt["status"] = "timeout"
                raise ProviderFailure("EXECUTION_TIMEOUT", attempts) from None
            except Exception:
                attempt["status"] = "failure"
                raise ProviderFailure("INFERENCE_FAILED", attempts) from None
            finally:
                attempt.setdefault("duration_sec", time.perf_counter() - started)
                if client is not None and callable(getattr(client, "close", None)):
                    try:
                        client.close()
                    except Exception:
                        attempt["client_close_status"] = "failed"
        raise ProviderFailure("INFERENCE_FAILED", attempts)


def _validate_attempts(result: dict, reserved: int) -> None:
    attempts = result.get("attempts")
    if not isinstance(attempts, list) or len(attempts) != reserved:
        raise EvaluationExecutionError("공급자 시도 수와 예약 호출 수가 다릅니다.")
    for attempt in attempts:
        if not isinstance(attempt, dict):
            raise EvaluationExecutionError("공급자 시도 기록은 객체여야 합니다.")
        usage = attempt.get("usage")
        if usage is not None:
            if not isinstance(usage, dict):
                raise EvaluationExecutionError("공급자 usage 형식이 잘못되었습니다.")
            for key in ("input_tokens", "cached_input_tokens", "output_tokens", "thinking_tokens", "total_tokens"):
                value = usage.get(key)
                if value is not None and (type(value) is not int or value < 0):
                    raise EvaluationExecutionError("공급자 token usage는 관측 정수 또는 null이어야 합니다.")
            cached, tokens = usage.get("cached_input_tokens"), usage.get("input_tokens")
            if cached is not None and tokens is not None and cached > tokens:
                raise EvaluationExecutionError("캐시 입력 토큰이 전체 입력 토큰보다 많습니다.")


def _check_deadline(deadline: datetime, started: float | None = None,
                    timeout_sec: float | None = None) -> None:
    if (datetime.now(timezone.utc) >= deadline or
            (started is not None and timeout_sec is not None
             and time.perf_counter() - started >= timeout_sec)):
        raise ExecutionTimeoutError("전체 평가 실행 기한을 초과했습니다.")


def _postprocess(intermediate: dict, adapted, mode: str,
                 before_validation: Callable | None = None) -> tuple[dict, dict | None]:
    if mode == "HYBRID":
        # 결합 과정의 review-first 후보 선택은 유지하되, V1 캡처가 최종 원문
        # 검증보다 앞서도록 서비스 기본 검증을 평가 경로에서만 위임한다.
        merged = merge_extraction(
            deepcopy(intermediate), adapted.document_input, validate_result=False,
        )
        response, trace = merged.result, merged.merge_trace
    else:
        gemini_input = deepcopy(adapted.document_input)
        gemini_input["date_candidates"] = []
        response = normalize_extraction(deepcopy(intermediate), gemini_input,
                                        date_candidate_policy=DateCandidatePolicy.MODEL_ONLY)
        trace = None
    if before_validation is not None:
        before_validation(deepcopy(response), deepcopy(trace))
    common_validation_input = deepcopy(adapted.document_input)
    validate_extraction_result(response)
    validate_grounding(response, common_validation_input,
                       date_candidate_policy=DateCandidatePolicy.REVIEW_FIRST)
    validate_cross_field_consistency(response)
    response = restore_extraction_sources(response, adapted)
    validate_extraction_result(response)
    validate_cross_field_consistency(response)
    return response, trace


def execute_evaluation(
    *, document: EvaluationDocument, config: EvaluationConfig, provider: Any,
    budget: CallBudget, phase: str = "quality", mode: str | None = None,
    parser: Callable = parse_document, pilot_manifest_path: Path | None = None,
) -> dict[str, Any]:
    """품질 비교는 한 응답으로 A/B/C, 운영 비교는 지정 한 경로를 새로 실행한다.

    실제 실행 전 검수 게이트를 통과해야 한다. 동일 배치의 모든 호출은 같은 budget을
    전달해야 하며, 반환한 원시 응답·추적·상세 보고서는 공개 저장하지 않는다.
    """
    rule_only = phase == "operational" and mode == "RULE_ONLY"
    config.validate(require_model=not rule_only)
    budget.validate()
    if phase not in {"quality", "operational"} or (phase == "operational" and mode not in MODES):
        raise EvaluationExecutionError("평가 종류·모드가 잘못되었습니다.")
    network = False if rule_only else getattr(provider, "network_allowed", None)
    if not rule_only and (type(network) is not bool or (config.execution_origin == "synthetic" and network)):
        raise EvaluationExecutionError("합성 검증에서 네트워크 공급자를 사용할 수 없습니다.")
    if config.execution_origin == "actual":
        if document.synthetic:
            raise EvaluationExecutionError("합성 문서를 실제 측정으로 표시할 수 없습니다.")
        if pilot_manifest_path is not None:
            from evaluation.pilot_dataset import require_pilot_document
            review = require_pilot_document(document, pilot_manifest_path)
        else:
            review = require_reviewed_document(document)
    else:
        if document.synthetic is not True:
            raise EvaluationExecutionError("합성 문서 분류가 필요합니다.")
        review = None
    if config.execution_origin == "actual" and network:
        maximum_attempt_cost(config, budget, 0)
        if (not isinstance(config.input_config.measure, GeminiTokenMeter)
                or config.input_config.measure.model_id != config.model_id):
            raise EvaluationExecutionError("실제 공급자에는 동일 모델의 토큰 계측기가 필요합니다.")
    started = time.perf_counter()
    started_at = datetime.now(timezone.utc)
    deadline = started_at + timedelta(seconds=config.timeout_sec)
    report = {
        "execution_id": uuid4().hex,
        "execution_version": VERSION, "document_id": document.document_id,
        "source_sha256": document.source_sha256, "dataset_version": document.dataset_version,
        "split": document.split, "review": review, "phase": phase,
        "execution_origin": "LIVE_GEMINI" if network else "MOCK_PROVIDER",
        "performance_evaluation": config.execution_origin == "actual" and network,
        "measurement_status": "measured" if config.execution_origin == "actual" and network else "synthetic_contract_check",
        "input_adaptation_measurement_basis": (
            "local_unicode_codepoints" if rule_only else config.measurement_basis
        ),
        "started_at": started_at.isoformat(), "deadline_at": deadline.isoformat(),
        "model_id": config.model_id, "generation_settings": deepcopy(GENERATION_SETTINGS),
        "max_output_tokens": config.max_output_tokens,
        "response_policy": {"json_repair": False, "quote_repair": False,
                            "shared_date_validation": "REVIEW_FIRST",
                            "hybrid_merge_validation": "deferred_until_after_v1_capture"},
        "prompt_sha256": digest(config.system_instruction), "versions": deepcopy(config.versions),
        "preprocessing_mode": config.input_config.preprocessing_mode.value,
        "input_budget": config.input_config.budget, "timeout_sec": config.timeout_sec,
        "measurement_basis": config.measurement_basis,
        "call_budget": {"scope": budget.scope, "max_calls": budget.max_calls,
                        "approved_cost_limit_usd": budget.approved_cost_limit_usd},
        "stages_sec": {}, "attempts": [], "runs": [], "pre_validation_runs": [], "status": "failure",
        "usage_contract_status": "not_checked",
        "quality_response_reused": phase == "quality", "cost_comparison_eligible": phase == "operational",
    }
    stage = "input_validation"
    stage_start = started
    reserved_before = budget.spent_calls
    meter_calls_before = getattr(config.input_config.measure, "calls", 0)
    check_deadline = lambda: _check_deadline(deadline, started, config.timeout_sec)
    try:
        check_deadline()
        if file_digest(document.source_path) != document.source_sha256:
            raise EvaluationExecutionError("원본 해시가 바뀌었습니다.")
        report["stages_sec"][stage] = time.perf_counter() - stage_start
        stage, stage_start = "parsing", time.perf_counter()
        parsed = parser(str(document.source_path), deadline_at=deadline)
        check_deadline()
        report["stages_sec"][stage] = time.perf_counter() - stage_start
        if parsed.get("status") != "success":
            if parsed.get("error", {}).get("code") == "EXECUTION_TIMEOUT":
                raise ExecutionTimeoutError("파싱/OCR 기한을 초과했습니다.")
            raise EvaluationExecutionError("파싱/OCR이 실패했습니다.")
        report["parsed_sha256"] = digest(parsed)
        report["ocr_duration_ms"] = parsed.get("stage_metrics", {}).get("ocr_duration_ms")
        stage, stage_start = "common_structure", time.perf_counter()
        common = build_common_document(parsed)
        report["common_input_sha256"] = digest(common)
        report["stages_sec"][stage] = time.perf_counter() - stage_start
        stage, stage_start = "input_adaptation", time.perf_counter()
        measured = {}
        # Standalone A uses only deterministic local sizing. The model request
        # meter is reserved for B/C after their shared input has been built.
        adapter_config = (
            replace(config.input_config, measure=lambda text: len(text))
            if rule_only else config.input_config
        )
        adapted = adapt_extraction_input(common, document_id=document.document_id,
                                         config=adapter_config,
                                         timing_observer=lambda key, value: measured.update({key: value}))
        report["stages_sec"].update(measured)
        report["stages_sec"]["input_adapter_overhead"] = max(
            0.0, time.perf_counter() - stage_start - sum(measured.values()))
        if adapted.status != "ready":
            raise EvaluationExecutionError("평가 모델 입력이 불완전합니다.")
        check_deadline()
        model_input = deepcopy(adapted.document_input)
        model_input["date_candidates"] = []
        report["model_input_sha256"] = digest(model_input)
        report["model_request_uses_rule_candidates"] = False
        report["model_input"] = model_input
        report["rule_candidates"] = deepcopy(adapted.document_input["date_candidates"])
        report["rule_candidates_sha256"] = digest(report["rule_candidates"])
        report["adapter_trace"] = deepcopy(adapted.trace)
        report["source_restoration_context"] = deepcopy(adapted._recovery_context)
        report["input_config"] = {"budget": config.input_config.budget,
                                  "timezone_name": config.input_config.timezone_name,
                                  "template": deepcopy(config.input_config.template),
                                  "annotations": deepcopy(config.input_config.annotations),
                                  "contexts": deepcopy(config.input_config.contexts)}
        modes = MODES if phase == "quality" else (mode,)
        if "RULE_ONLY" in modes:
            report["runs"].append({"mode": "RULE_ONLY", "status": "success",
                                   "model_input_budget_evaluated": False,
                                   "model_api_calls": 0, "token_count_api_calls": 0,
                                   "payload_type": "rule_candidates",
                                   "date_candidates": deepcopy(adapted.document_input["date_candidates"]),
                                   "supported_fields": ["periods", "final_deadlines"],
                                   "unsupported_fields": [f for f in FIELDS if f not in {"periods", "final_deadlines"}]})
        if any(m in {"GEMINI_ONLY", "HYBRID"} for m in modes):
            stage, stage_start = "model_input_budget", time.perf_counter()
            model_contents = _serialize_model_input(model_input)
            report["serialized_model_input_sha256"] = digest(model_contents)
            meter = config.input_config.measure
            if isinstance(meter, GeminiTokenMeter):
                measured_request = meter.count_request(model_contents, config.system_instruction)
                measurement_scope = "compact_model_json_and_system_instruction_tokens"
            else:
                request_text = json.dumps({
                    "contents": json.loads(model_contents),
                    "system_instruction": config.system_instruction,
                    "generation_settings": GENERATION_SETTINGS,
                }, ensure_ascii=False, sort_keys=True)
                measured_request = meter(request_text)
                measurement_scope = "compact_serialized_request_envelope_test_codepoints"
            if type(measured_request) is not int or measured_request < 0:
                raise EvaluationExecutionError("전체 요청 계측값은 0 이상의 정수여야 합니다.")
            report["model_request_measured_size"] = measured_request
            report["request_measurement_scope"] = measurement_scope
            if measured_request > config.input_config.budget:
                raise EvaluationExecutionError("최종 단일 모델 요청이 고정 예산을 초과합니다.")
            report["stages_sec"][stage] = time.perf_counter() - stage_start
            check_deadline()
            stage, stage_start = "model", time.perf_counter()
            supplied = provider.generate(deepcopy(model_input), config, deadline, budget)
            # 관측 자료는 계약 검증 실패 시에도 비공개 보고서에서 잃지 않는다.
            report["attempts"] = deepcopy(supplied["attempts"])
            report["raw_response"] = supplied["raw_response"]
            report["raw_response_sha256"] = digest(supplied["raw_response"])
            try:
                _validate_attempts(supplied, budget.spent_calls - reserved_before)
                report["usage_contract_status"] = "valid"
            except EvaluationExecutionError:
                report["usage_contract_status"] = "invalid"
                raise
            report["stages_sec"][stage] = time.perf_counter() - stage_start
            check_deadline()
            stage, stage_start = "response_parsing", time.perf_counter()
            intermediate = _strict_json(supplied["raw_response"])
            report["pre_validation_intermediate"] = deepcopy(intermediate)
            report["stages_sec"][stage] = time.perf_counter() - stage_start
            for selected in (m for m in modes if m != "RULE_ONLY"):
                stage, stage_start = selected.lower() + "_postprocessing", time.perf_counter()
                try:
                    def capture_before_validation(response, trace):
                        report["pre_validation_runs"].append({
                            "mode": selected, "response": response, "merge_trace": trace,
                            "document_input": deepcopy(adapted.document_input),
                            "adapter_trace": deepcopy(adapted.trace)})
                    response, trace = _postprocess(intermediate, adapted, selected,
                                                   capture_before_validation)
                    check_deadline()
                    report["runs"].append({"mode": selected, "status": "success", "response": response,
                                           "merge_trace": trace,
                                           "raw_response_sha256": report["raw_response_sha256"]})
                except ExecutionTimeoutError:
                    raise
                except Exception as exc:
                    report["runs"].append({"mode": selected, "status": "failure",
                                           "error_type": type(exc).__name__,
                                           "raw_response_sha256": report["raw_response_sha256"]})
                report["stages_sec"][stage] = time.perf_counter() - stage_start
        check_deadline()
        report["status"] = "success" if all(r["status"] == "success" for r in report["runs"]) else "failure"
    except Exception as exc:
        if isinstance(exc, ProviderFailure):
            report["attempts"] = deepcopy(exc.attempts)
            if exc.code == "FREE_QUOTA_EXHAUSTED":
                report["quota_exhausted"] = True
                report["retry_after_sec"] = exc.retry_after_sec
        report["status"] = "timeout" if isinstance(exc, ExecutionTimeoutError) or getattr(exc, "code", None) == "EXECUTION_TIMEOUT" else "failure"
        report["error_type"] = type(exc).__name__
        error_codes = {"MISSING_API_KEY", "CALL_BUDGET_EXCEEDED", "CALL_OR_COST_BUDGET_EXCEEDED", "FREE_QUOTA_EXHAUSTED", "EXECUTION_TIMEOUT",
                       "SERVER_ERROR", "INFERENCE_FAILED", "INVALID_JSON"}
        code = getattr(exc, "code", None)
        report["error_code"] = (code if isinstance(code, str) and code in error_codes else "EXECUTION_TIMEOUT"
                                if isinstance(exc, ExecutionTimeoutError) else
                                "EVALUATION_CONTRACT_VIOLATION" if isinstance(exc, EvaluationExecutionError)
                                else "INTERNAL_ERROR")
        report["failed_stage"] = stage
        report["stages_sec"][stage] = time.perf_counter() - stage_start
        present = {run["mode"] for run in report["runs"]}
        for selected in MODES if phase == "quality" else (mode,):
            if selected not in present:
                report["runs"].append({"mode": selected, "status": report["status"]})
    report["elapsed_sec"] = time.perf_counter() - started
    report["within_service_deadline"] = report["status"] == "success" and report["elapsed_sec"] <= config.timeout_sec
    report["api_calls"] = budget.spent_calls - reserved_before
    report["batch_reserved_cost_usd"] = budget.reserved_cost_usd
    report["token_count_api_calls"] = getattr(config.input_config.measure, "calls", 0) - meter_calls_before
    report["batch_token_count_api_calls"] = getattr(config.input_config.measure, "calls", None)
    try:
        _validate_attempts({"attempts": report["attempts"]}, report["api_calls"])
        if report["usage_contract_status"] != "invalid":
            report["usage_contract_status"] = "valid"
    except EvaluationExecutionError:
        report["usage_contract_status"] = "invalid"
    report["usage_status"] = "invalid" if report["usage_contract_status"] == "invalid" else "complete" if report["attempts"] and all(
        isinstance(a.get("usage"), dict) and all(a["usage"].get(k) is not None for k in ("input_tokens", "cached_input_tokens", "output_tokens", "thinking_tokens", "total_tokens"))
        for a in report["attempts"]) else "partial" if any(a.get("usage") for a in report["attempts"]) else "not_available"
    for run in report["runs"]:
        run["run_id"] = report["execution_id"] + "/" + run["mode"]
        for key in ("source_sha256", "parsed_sha256", "common_input_sha256", "model_input_sha256", "rule_candidates_sha256"):
            run[key] = report.get(key)
    return report


def write_private_report(report: dict, path: Path) -> None:
    """원시 응답을 포함한 새 실행 기록은 기존 비공개 보고서 경로에만 저장한다."""
    root = ROOT / "evaluation/validation_reports"
    _private_path(path, root)
    if path.suffix != ".json":
        raise EvaluationExecutionError("비공개 JSON 보고서 경로가 필요합니다.")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2, allow_nan=False)
        file.write("\n")


def estimate_usage_cost(report: dict, pricing: dict) -> dict:
    """실제 제공 usage와 명시적 요금 근거만으로 계산하고 결측은 추정하지 않는다."""
    keys = ("input_tokens", "output_tokens", "thinking_tokens")
    if (pricing.get("model_id") != report.get("model_id") or not pricing.get("source_url")
            or not pricing.get("as_of")):
        raise EvaluationExecutionError("같은 모델의 요금 출처·확인일이 필요합니다.")
    rates = pricing.get("usd_per_million_tokens", {})
    if any(type(rates.get(k)) not in {int, float} or not math.isfinite(rates[k]) or rates[k] < 0 for k in keys):
        raise EvaluationExecutionError("입력·출력·생각 토큰 단가를 명시해야 합니다.")
    attempts = report.get("attempts", [])
    calls = report.get("api_calls")
    if (type(calls) is not int or calls < 0 or not isinstance(attempts, list)
            or any(not isinstance(a, dict) for a in attempts)):
        raise EvaluationExecutionError("비용 집계에는 관측 호출 수와 시도 배열이 필요합니다.")
    mismatch = calls != len(attempts)
    missing = sum(not isinstance(a.get("usage"), dict)
                  or any(a["usage"].get(k) is None for k in (*keys, "cached_input_tokens"))
                  for a in attempts)
    missing += max(0, calls - len(attempts))
    amount = None
    if report.get("api_calls") == 0 and not attempts:
        amount = 0.0
    if attempts and not missing and not mismatch and report.get("usage_contract_status") != "invalid":
        _validate_attempts({"attempts": attempts}, len(attempts))
        cached = sum(a["usage"]["cached_input_tokens"] for a in attempts)
        cached_rate = rates.get("cached_input_tokens")
        if cached and (type(cached_rate) not in {int, float} or not math.isfinite(cached_rate) or cached_rate < 0):
            raise EvaluationExecutionError("캐시 입력 토큰의 적용 요금이 필요합니다.")
        amount = sum((a["usage"]["input_tokens"] - a["usage"]["cached_input_tokens"]) * rates["input_tokens"]
                     + a["usage"]["cached_input_tokens"] * (cached_rate or 0)
                     + sum(a["usage"][k] * rates[k] for k in ("output_tokens", "thinking_tokens"))
                     for a in attempts) / 1_000_000
    return {"estimated_cost_usd": amount, "missing_usage_attempts": missing,
            "attempt_count_mismatch": mismatch, "usage_contract_status": report.get("usage_contract_status"),
            "observed_attempts": len(attempts), "pricing": deepcopy(pricing),
            "comparison_eligible": report.get("phase") == "operational",
            "actual_invoice": False}


def project_evaluation_cost(pilot_costs: list[dict], planned_documents: int) -> dict:
    """관측 파일럿 비용의 단순 평균으로 계획치를 제시하며 승인으로 취급하지 않는다."""
    if type(planned_documents) is not int or planned_documents < 1:
        raise EvaluationExecutionError("예정 문서 수가 필요합니다.")
    values = [row.get("estimated_cost_usd") for row in pilot_costs]
    if not values or any(type(value) not in {int, float} or not math.isfinite(value) or value < 0 for value in values):
        return {"projected_cost_usd": None, "pilot_documents": len(values),
                "planned_documents": planned_documents, "status": "insufficient_usage_or_pricing",
                "authorization": "user_cost_limit_required"}
    return {"projected_cost_usd": sum(values) / len(values) * planned_documents,
            "pilot_documents": len(values), "planned_documents": planned_documents,
            "status": "planning_estimate_not_invoice", "authorization": "user_cost_limit_required"}
