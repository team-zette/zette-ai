import importlib
import json
import logging
import os
import sys
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import best_match

from evaluation.validators.validation_helpers import lint_answer
from ai.extraction_errors import (
    EmptyResponseError,
    EvidenceDiagnostic,
    ExecutionTimeoutError,
    ExtractionConfigError,
    ExtractionInputError,
    InferenceError,
    OutputValidationError,
)
from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.extraction_validator import (
    find_possible_omissions,
    validate_cross_field_consistency,
    validate_grounding,
)
from ai.gemini_input import serialize_gemini_input
from extraction.input_adapter import (
    ExtractionInputAdapterResult,
    restore_extraction_sources,
)


# =========================================================
# 0. 전송 오류 타입
# =========================================================

def _load_transport_errors():
    """설치된 HTTP 클라이언트의 전송 오류 타입을 수집한다.

    google-genai 3.x는 httpx2를 사용하며, SDK는 전송 오류를 감싸지 않고
    그대로 전파한다. 이전 버전 호환을 위해 httpx도 있으면 함께 처리한다.
    """
    timeout_types = [TimeoutError]
    transport_types = []

    for module_name in ("httpx2", "httpx"):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue

        timeout_type = getattr(module, "TimeoutException", None)
        transport_type = getattr(module, "TransportError", None)

        if isinstance(timeout_type, type):
            timeout_types.append(timeout_type)

        if isinstance(transport_type, type):
            transport_types.append(transport_type)

    return tuple(timeout_types), tuple(transport_types)


# ConnectTimeout처럼 타임아웃이면서 전송 오류인 예외가 있으므로
# except 절에서는 반드시 타임아웃을 먼저 처리한다.
_TIMEOUT_ERRORS, _TRANSPORT_ERRORS = _load_transport_errors()


# =========================================================
# 1. 기본 설정
# =========================================================

ROOT = Path(__file__).resolve().parents[1]

load_dotenv(ROOT / ".env")

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

MAX_ATTEMPTS = 3
CALL_TIMEOUT_SEC = 30.0
MIN_REGENERATION_SEC = 5.0
RECOVERABLE_LINT_RULES = {
    "UNKNOWN_DEPENDENCY", "MISSING_DATE_REVIEW_REASON", "MISSING_EVIDENCE_REVIEW_REASON",
    "DATE_PRECISION_MISMATCH", "INVALID_DATE_BOUNDARY", "REVERSED_DATE_RANGE",
    "POINT_DATE_BOUNDARIES_DIFFER", "INVALID_ITEM_PREFIX", "DUPLICATE_ITEM_ID",
    "MISSING_ABSENCE_SCOPE", "NOT_APPLICABLE_NOT_EXCLUSIVE",
    "ALTERNATIVE_SET_OPERATOR_MISMATCH", "ALTERNATIVE_ITEM_REQUIRED",
    "ALTERNATIVE_BUNDLE_OPERATOR_MISMATCH", "ALTERNATIVE_CLAUSE_OPERATOR_MISMATCH",
}
RECOVERABLE_SCHEMA_RULES = {"required", "type", "enum", "const", "format", "anyOf", "oneOf"}

RETURN_MARGIN_SEC = float(
    os.getenv("GEMINI_RETURN_MARGIN_SEC", "10")
)
DEBUG_ARTIFACT_SCOPES = {"synthetic_development", "internal_evaluation"}


# =========================================================
# 2. 프롬프트 로딩
# =========================================================

def load_system_prompt():
    path = ROOT / "docs" / "extraction_prompt.md"
    markdown = path.read_text(encoding="utf-8")

    section_marker = "## 프롬프트 전문"

    if section_marker not in markdown:
        raise ExtractionConfigError(
            "프롬프트 전문 섹션을 찾을 수 없습니다.",
            reason="PROMPT_NOT_FOUND",
        )

    section = markdown.split(section_marker, 1)[1]

    start_marker = "```text"
    end_marker = "```"

    if start_marker not in section:
        raise ExtractionConfigError(
            "프롬프트 코드 블록을 찾을 수 없습니다.",
            reason="PROMPT_NOT_FOUND",
        )

    prompt = (
        section.split(start_marker, 1)[1]
        .split(end_marker, 1)[0]
        .strip()
    )

    if not prompt:
        raise ExtractionConfigError(
            "프롬프트가 비어 있습니다.",
            reason="PROMPT_EMPTY",
        )

    return prompt


# =========================================================
# 3. 테스트 예시 로딩
# =========================================================

def load_example(example_id="multiple_schedules"):
    path = (
        ROOT
        / "evaluation"
        / "examples"
        / "extraction_prompt_examples.json"
    )

    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    for example in data["examples"]:
        if example["example_id"] == example_id:
            return example

    raise ValueError(
        f"테스트 문서를 찾을 수 없습니다: {example_id}"
    )


# =========================================================
# 4. 출력 JSON 스키마 로딩
# =========================================================

def load_output_schema():
    """현재 결과 계약의 fields 검증 스키마를 외부 참조 없이 반환한다.

    1.1.0은 1.0.0 정규화 정의를 재사용한다. Gemini 응답 검증은 네트워크
    스키마 조회를 해서는 안 되므로, 여기에서 레거시 정의를 로컬로 포함한다.
    """
    schema_path = ROOT / "evaluation" / "schemas" / "answer_key_v1.1.schema.json"
    legacy_path = ROOT / "evaluation" / "schemas" / "answer_key.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
    legacy_id = legacy["$id"]

    def rewrite_references(value, *, legacy_definitions: bool = False):
        if isinstance(value, list):
            return [rewrite_references(item, legacy_definitions=legacy_definitions) for item in value]
        if not isinstance(value, dict):
            return value
        copied = {}
        for key, item in value.items():
            if key == "$ref" and isinstance(item, str):
                if item.startswith(f"{legacy_id}#/$defs/"):
                    copied[key] = item.replace(
                        f"{legacy_id}#/$defs/", "#/$defs/legacy_definitions/", 1
                    )
                elif legacy_definitions and item.startswith("#/$defs/"):
                    copied[key] = item.replace(
                        "#/$defs/", "#/$defs/legacy_definitions/", 1
                    )
                else:
                    copied[key] = item
            else:
                copied[key] = rewrite_references(
                    item, legacy_definitions=legacy_definitions
                )
        return copied

    schema = rewrite_references(schema)
    schema.setdefault("$defs", {})["legacy_definitions"] = rewrite_references(
        deepcopy(legacy.get("$defs", {})), legacy_definitions=True
    )

    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["fields"],
        "properties": {
            "fields": schema["properties"]["fields"]
        },
        "$defs": schema.get("$defs", {}),
    }


# =========================================================
# 5. JSON 스키마 및 의미 규칙 검증
# =========================================================

def _describe_schema_error(error):
    """스키마 오류를 '위치: 검사 종류 (실제 원인)' 형태로 설명한다.

    anyOf처럼 하위 조건이 있는 오류는 가장 관련 있는 하위 오류의
    속성 위치와 메시지를 함께 보여준다. 원문 값은 길이를 제한한다.
    """
    location = ".".join(map(str, error.path))
    line = f"- {location}: {error.validator}"

    if error.context:
        cause = best_match(error.context)
        cause_location = ".".join(map(str, cause.path)) or "(객체)"
        line += f" ({cause_location}: {cause.message[:120]})"

    return line


def validate_extraction_result(result):
    extraction_schema = load_output_schema()

    validator = Draft202012Validator(
        extraction_schema,
        format_checker=FormatChecker(),
    )

    validation_errors = sorted(
        validator.iter_errors(result),
        key=lambda error: str(error.path),
    )

    if validation_errors:
        logging.warning(
            "Schema validation failed: error_count=%d",
            len(validation_errors),
        )

        for error in validation_errors[:10]:
            logging.warning(
                "Schema violation: schema_path=%s, rule=%s",
                ".".join(map(str, error.absolute_schema_path)),
                error.validator,
            )

            pending = list(error.context)
            logged_count = 0

            while pending and logged_count < 15:
                cause = pending.pop(0)

                if cause.context:
                    pending.extend(cause.context)
                    continue

                logging.warning(
                    "Schema violation detail: schema_path=%s, rule=%s",
                    ".".join(map(str, cause.absolute_schema_path)),
                    cause.validator,
                )

                logged_count += 1

        # unevaluatedProperties can be a consequence of a failed item branch.
        violations = [error for error in validation_errors if error.validator != "unevaluatedProperties"]
        violation = best_match(violations or validation_errors)
        path = list(violation.absolute_path)
        field = path[1] if len(path) >= 3 and path[0] == "fields" and path[1] in FIELDS else None
        index = path[2] if field and type(path[2]) is int else None
        raise OutputValidationError(
            "Gemini 응답이 JSON 스키마와 일치하지 않습니다.",
            reason="SCHEMA_MISMATCH",
            diagnostic=EvidenceDiagnostic(field=field, item_index=index, schema_rule=violation.validator),
        )

    lint_errors = lint_answer(
        result,
        enforce_current_contract=True,
    )

    if lint_errors:
        issue = lint_errors[0]
        details = "\n".join(
            f"- {error}"
            for error in lint_errors[:10]
        )

        raise OutputValidationError(
            "Gemini 응답이 의미 검증을 통과하지 못했습니다.\n"
            + details,
            reason="LINT_FAILED",
            diagnostic=EvidenceDiagnostic(
                lint_rule_id=getattr(issue, "rule_id", None),
                field=getattr(issue, "field", None),
                item_index=getattr(issue, "item_index", None),
            ),
        )

    return result


# =========================================================
# 6. 마감시각 계산
# =========================================================

def _parse_deadline(deadline_at):
    """ISO 8601 문자열 또는 datetime을 시간대 포함 datetime으로 변환한다."""
    if deadline_at is None:
        return None

    if isinstance(deadline_at, str):
        try:
            parsed = datetime.fromisoformat(deadline_at)
        except ValueError as exc:
            raise ExtractionInputError(
                "deadline_at 형식이 올바르지 않습니다.",
                reason="INVALID_DEADLINE",
            ) from exc

    elif isinstance(deadline_at, datetime):
        parsed = deadline_at

    else:
        raise ExtractionInputError(
            "deadline_at은 문자열 또는 datetime이어야 합니다.",
            reason="INVALID_DEADLINE",
        )

    if parsed.tzinfo is None:
        raise ExtractionInputError(
            "deadline_at에는 시간대 정보가 필요합니다.",
            reason="INVALID_DEADLINE",
        )

    return parsed


def _seconds_left(deadline):
    if deadline is None:
        return None

    return (
        deadline - datetime.now(timezone.utc)
    ).total_seconds()


def _call_timeout_sec(deadline, *, return_margin_sec=RETURN_MARGIN_SEC):
    if isinstance(return_margin_sec, bool) or not isinstance(return_margin_sec, (int, float)) or return_margin_sec < 0:
        raise ExtractionInputError(
            "return_margin_sec은 0 이상의 숫자여야 합니다.",
            reason="INVALID_DEADLINE",
        )
    left = _seconds_left(deadline)

    if left is None:
        return CALL_TIMEOUT_SEC

    usable = left - return_margin_sec

    if usable <= 0:
        raise ExecutionTimeoutError(
            "마감시각까지 남은 시간이 부족하여 "
            "Gemini를 호출하지 않았습니다.",
            reason="DEADLINE_EXCEEDED",
            retryable=False,
        )

    return min(CALL_TIMEOUT_SEC, usable)


# =========================================================
# 7. 실행시간 및 토큰 사용량
# =========================================================

def build_usage_summary(response, elapsed):
    summary = {
        "model": MODEL,
        "elapsed_sec": round(elapsed, 2),
        "input_tokens": None,
        "output_tokens": None,
        "thinking_tokens": None,
        "total_tokens": None,
        "estimated_cost_usd": None,
    }

    usage = getattr(response, "usage_metadata", None)

    if usage is not None:
        summary["input_tokens"] = usage.prompt_token_count
        summary["output_tokens"] = getattr(usage, "candidates_token_count", None)
        summary["thinking_tokens"] = getattr(usage, "thoughts_token_count", None)
        summary["total_tokens"] = usage.total_token_count
        # A complete token total can establish zero residual thinking tokens.
        if (summary["thinking_tokens"] is None
                and all(type(summary[key]) is int for key in ("input_tokens", "output_tokens", "total_tokens"))
                and summary["input_tokens"] + summary["output_tokens"] == summary["total_tokens"]):
            summary["thinking_tokens"] = 0

        price_in = os.getenv("GEMINI_PRICE_INPUT_PER_M")
        price_out = os.getenv("GEMINI_PRICE_OUTPUT_PER_M")

        if price_in and price_out and all(
            type(summary[key]) is int for key in ("input_tokens", "output_tokens", "thinking_tokens")
        ):
            billed_output = (
                summary["output_tokens"]
                + summary["thinking_tokens"]
            )

            summary["estimated_cost_usd"] = round(
                summary["input_tokens"]
                * float(price_in) / 1_000_000
                + billed_output
                * float(price_out) / 1_000_000,
                6,
            )

    return summary


def print_usage(response, elapsed):
    summary = build_usage_summary(response, elapsed)

    print("\n========== Gemini API 사용량 ==========")
    print(f"사용 모델: {summary['model']}")
    print(f"호출 시간: {summary['elapsed_sec']:.2f}초")

    if summary["input_tokens"] is None:
        print("토큰 사용량 정보가 제공되지 않았습니다.")
    else:
        print(f"입력 토큰: {summary['input_tokens']}")
        print(f"출력 토큰: {summary['output_tokens']}")
        print(f"사고 토큰: {summary['thinking_tokens']}")

        if summary["total_tokens"] is not None:
            print(f"총 토큰: {summary['total_tokens']}")
        else:
            print("총 토큰: 정보 없음")

    if summary["estimated_cost_usd"] is None:
        print(
            "예상 비용: 미계산 "
            "(GEMINI_PRICE_INPUT_PER_M / "
            "GEMINI_PRICE_OUTPUT_PER_M 설정 필요)"
        )
    else:
        print(
            f"예상 비용: 약 "
            f"${summary['estimated_cost_usd']}"
        )

    print("======================================\n")
    return summary


# =========================================================
# 8. 디버그 저장
# =========================================================

def _debug_dir(artifact_scope=None):
    """승인된 합성·내부 평가 실행에만 진단 저장소를 연다."""
    if artifact_scope not in DEBUG_ARTIFACT_SCOPES:
        return None
    value = os.getenv("GEMINI_DEBUG_DIR")

    if not value:
        return None

    path = Path(value)

    if not path.is_absolute():
        path = ROOT / path

    path.mkdir(parents=True, exist_ok=True)

    return path


def save_debug_response(response_text, example_id, error_type, *, artifact_scope=None):
    """명시적으로 분류된 비운영 실행의 원시 응답만 보관한다."""
    debug_dir = _debug_dir(artifact_scope)

    if debug_dir is None:
        return None

    timestamp = datetime.now().strftime(
        "%Y%m%d_%H%M%S_%f"
    )

    debug_path = (
        debug_dir
        / f"{example_id}_{error_type}_{timestamp}.json"
    )

    debug_path.write_text(
        response_text,
        encoding="utf-8",
    )

    print("\n검증 실패 응답을 설정된 디버그 저장소에 보관했습니다.")

    return debug_path


def save_success_output(result, example_id, *, artifact_scope=None):
    """명시적으로 분류된 비운영 실행의 성공 결과만 보관한다."""
    debug_dir = _debug_dir(artifact_scope)

    if debug_dir is None:
        return None

    output_path = (
        debug_dir / f"{example_id}_success.json"
    )

    output_path.write_text(
        json.dumps(
            result,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print("성공 응답을 설정된 디버그 저장소에 보관했습니다.")

    return output_path


# =========================================================
# 9. Gemini JSON 응답 파싱
# =========================================================

def parse_gemini_json(response_text, *, on_repair=None):
    """
    Gemini 응답을 JSON으로 파싱한다.

    JSON 끝에 불필요한 닫는 중괄호 하나가
    추가된 경우에만 제한적으로 복구한다.
    """

    try:
        return json.loads(response_text)

    except json.JSONDecodeError as original_error:
        text = response_text.rstrip()

        if (
            original_error.msg == "Extra data"
            and original_error.pos == len(text) - 1
            and text.endswith("}")
        ):
            try:
                recovered = json.loads(text[:-1])

                print(
                    "WARNING: JSON 끝의 불필요한 "
                    "닫는 중괄호 1개를 제거했습니다."
                )
                if on_repair is not None:
                    on_repair(original_error.pos)

                return recovered

            except json.JSONDecodeError:
                pass

        raise original_error


# =========================================================
# 10. 원문 인용 복구
# =========================================================

REPAIR_REVIEW_REASON = "normalization_uncertain"


def _mark_repaired(item, field_label, note):
    """자동 복구한 항목을 검토 대상으로 표시하고, 기존 설명은 유지한 채 이어 붙인다."""
    reasons = item.get("review_reasons")

    if reasons is None:
        reasons = []

    if not isinstance(reasons, list):
        raise OutputValidationError(
            f"{field_label}.review_reasons는 배열이어야 합니다.",
            reason="INVALID_STRUCTURE",
        )

    if REPAIR_REVIEW_REASON not in reasons:
        reasons.append(REPAIR_REVIEW_REASON)

    item["review_reasons"] = reasons

    existing = item.get("review_note")
    item["review_note"] = (
        f"{existing.strip()} {note}"
        if isinstance(existing, str) and existing.strip()
        else note
    )


def repair_document_quotes(intermediate, document_input):
    """원문 인용이 확인된 실행사항의 source_value만 보정한다."""

    fields = intermediate.get("fields", {})
    paragraphs = document_input.get("paragraphs", [])

    if not isinstance(fields, dict):
        raise OutputValidationError(
            "Gemini fields는 객체여야 합니다.",
            reason="INVALID_STRUCTURE",
        )

    if not isinstance(paragraphs, list):
        raise ExtractionInputError(
            "document_input.paragraphs는 배열이어야 합니다.",
            reason="INVALID_STRUCTURE",
        )

    items = fields.get("required_documents", [])
    action_items = fields.get("required_actions", [])

    if not isinstance(items, list) or not isinstance(action_items, list):
        raise OutputValidationError(
            "required_documents와 required_actions는 배열이어야 합니다.",
            reason="INVALID_STRUCTURE",
        )

    # required_actions의 source_value가 원문에 없는 경우 복구
    for item_index, item in enumerate(action_items):
        if not isinstance(item, dict):
            continue

        index = item.get("paragraph_index")
        quote = item.get("evidence_quote")
        source_value = item.get("source_value")
        normalized = item.get("normalized_value")

        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or index < 0
            or index >= len(paragraphs)
            or not isinstance(quote, str)
            or not quote
            or not isinstance(source_value, str)
            or not source_value
            or not isinstance(normalized, dict)
            or not isinstance(normalized.get("action"), str)
            or not normalized.get("action")
        ):
            continue

        paragraph_data = paragraphs[index]

        if not isinstance(paragraph_data, dict):
            continue

        paragraph = paragraph_data.get("text", "")

        if not isinstance(paragraph, str) or not paragraph:
            continue

        # 인용문이 원문에 정확히 있어야만 복구한다.
        if quote not in paragraph:
            continue

        # source_value가 이미 원문에 있다면 유지한다.
        if source_value in paragraph:
            continue

        # 원문에 없는 요약 표현 대신 원문 인용을 사용한다.
        item["source_value"] = quote

        # 인용문의 존재만으로 행동의 의미까지 검증할 수는 없으므로
        # 자동 확정하지 않고 사람의 검토가 필요하도록 표시한다.
        _mark_repaired(
            item,
            f"required_actions[{item_index}]",
            "원문 인용을 기준으로 source_value를 복구했습니다. "
            "추출된 행동의 의미가 원문과 일치하는지 확인이 필요합니다.",
        )

        logging.info(
            "Source value repaired for required_actions[%d], paragraph_index=%d",
            item_index,
            index,
        )

    return intermediate


# =========================================================
# 11. Gemini 클라이언트
# =========================================================

def _make_client(api_key, timeout_sec):
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=int(timeout_sec * 1000),
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def _map_client_error(exc):
    """errors.ClientError(4xx)를 계약 오류로 변환한다.

    전송 계층 오류(타임아웃·연결 실패)는 ClientError가 아니므로
    extract_information_with_metadata의 except 절에서 처리한다.
    """
    code = getattr(exc, "code", None)

    if code == 429:
        return InferenceError(
            "Gemini 사용량 제한(429)이 발생했습니다. "
            "할당량 및 요금제를 확인해 주세요.",
            reason="RATE_LIMITED",
            retryable=True,
        )

    if code in (401, 403):
        return ExtractionConfigError(
            f"Gemini API 인증 오류({code})입니다. "
            "API 키와 권한을 확인해 주세요.",
            reason="AUTH_ERROR",
        )

    return InferenceError(
        f"Gemini API 요청 오류: {code}",
        reason="BAD_REQUEST",
        retryable=False,
    )


# =========================================================
# 12. Gemini 응답 처리
# =========================================================

def _requires_source_adapter(document_input):
    """어댑터 인덱스가 있는 입력은 원문 복원 컨텍스트를 필수로 요구한다."""
    paragraphs = document_input.get("paragraphs") if isinstance(document_input, dict) else None
    return isinstance(paragraphs, list) and any(
        isinstance(paragraph, dict) and "input_index" in paragraph
        for paragraph in paragraphs
    )


def _process_response(
    response,
    document_input,
    example_id,
    source_adapter=None,
    *,
    hybrid=False,
    debug_artifact_scope=None,
    on_json_repair=None,
):
    """응답 파싱 → 인용 복구 → 정규화 → 검증."""

    if _requires_source_adapter(document_input) and source_adapter is None:
        raise OutputValidationError(
            "어댑터 입력의 원문 복원 컨텍스트가 필요합니다.",
            reason="SOURCE_RESTORATION_REQUIRED",
        )

    # 1. 빈 응답 검사
    if not response.text:
        raise EmptyResponseError(
            "Gemini가 빈 응답을 반환했습니다.",
            reason="EMPTY_RESPONSE",
        )

    # 2. JSON 파싱
    try:
        intermediate = parse_gemini_json(response.text, on_repair=on_json_repair)

    except json.JSONDecodeError as exc:
        save_debug_response(
            response_text=response.text,
            example_id=example_id,
            error_type="invalid_json",
            artifact_scope=debug_artifact_scope,
        )

        raise OutputValidationError(
            "Gemini 응답이 올바른 JSON 형식이 아닙니다.",
            reason="INVALID_JSON",
            diagnostic=EvidenceDiagnostic(json_error_offset=exc.pos),
        ) from exc

    # JSON 최상위 값은 반드시 객체여야 한다.
    if not isinstance(intermediate, dict):
        save_debug_response(
            response_text=response.text,
            example_id=example_id,
            error_type="invalid_structure",
            artifact_scope=debug_artifact_scope,
        )
        raise OutputValidationError(
            "Gemini 응답의 최상위 값은 JSON 객체여야 합니다.",
            reason="OUTPUT_VALIDATION_FAILED",
        )

    # 3. 원문 인용 복구 후 최종 JSON 변환 및 검증
    try:
        intermediate = repair_document_quotes(
            intermediate,
            document_input,
        )
        merged = None
        source_trace: dict[str, int] = {}
        evidence_trace: dict[str, EvidenceDiagnostic] = {}

        if hybrid:
            from ai.extraction_merger import merge_extraction

            merged = merge_extraction(intermediate, document_input, evidence_trace=evidence_trace)
            result = merged.result
            source_trace = merged.source_trace or {}
        else:
            result = normalize_extraction(
                intermediate,
                document_input,
                source_trace=source_trace,
                evidence_trace=evidence_trace,
            )

        validate_extraction_result(result)

        if not hybrid:
            validate_grounding(
                result,
                document_input,
                source_trace=source_trace,
            )

        validate_cross_field_consistency(result)
        if source_adapter is not None:
            if (
                not isinstance(source_adapter, ExtractionInputAdapterResult)
                or source_adapter.document_input != document_input
            ):
                raise OutputValidationError(
                    "응답 원문 복원 컨텍스트가 추출 입력과 일치하지 않습니다.",
                    reason="SOURCE_RESTORATION_FAILED",
                )
            result = restore_extraction_sources(
                result,
                source_adapter,
                source_trace=source_trace,
                evidence_trace=evidence_trace,
            )
            validate_extraction_result(result)
            validate_cross_field_consistency(result)

    except OutputValidationError:
        save_debug_response(
            response_text=json.dumps(
                intermediate,
                ensure_ascii=False,
                indent=2,
            ),
            example_id=example_id,
            error_type="validation_failed",
            artifact_scope=debug_artifact_scope,
        )

        raise

    # 4. 누락 가능성 점검
    omissions = find_possible_omissions(result)

    if omissions:
        print(
            "WARNING: 같은 문단에 실행사항이 없는 "
            f"서류 항목 {len(omissions)}건 (확인 필요)"
        )

    print("PASS: Gemini 응답 검증 완료!")

    if hybrid:
        from ai.extraction_merger import HybridMergeResult

        return HybridMergeResult(result=result, merge_trace=merged.merge_trace)
    return result


# =========================================================
# 13. Gemini API 호출
# =========================================================

def _can_regenerate(exc: OutputValidationError) -> bool:
    diagnostic = exc.diagnostic or EvidenceDiagnostic()
    if exc.reason == "INVALID_JSON":
        return True
    if exc.reason == "QUOTE_NOT_IN_SOURCE":
        # A longer exact quote can disambiguate existing text. Missing text cannot.
        return diagnostic.restoration_reason == "ambiguous_match" and (diagnostic.candidate_count or 0) > 1
    if exc.reason == "SCHEMA_MISMATCH":
        return diagnostic.item_index is not None and diagnostic.schema_rule in RECOVERABLE_SCHEMA_RULES
    return exc.reason == "LINT_FAILED" and diagnostic.lint_rule_id in RECOVERABLE_LINT_RULES


def extract_information_with_metadata(
    document_input,
    system_instruction,
    example_id="unknown",
    deadline_at=None,
    source_adapter=None,
    *,
    hybrid=False,
    model_id=None,
    return_margin_sec=None,
    debug_artifact_scope=None,
    diagnostic_observer=None,
):
    """
    정보를 추출하고 (결과, 실행 메타데이터)를 반환한다.

    deadline_at:
        작업 전체의 마감시각.
        ISO 8601 문자열 또는 시간대 포함 datetime.
    """

    if isinstance(document_input, ExtractionInputAdapterResult):
        if source_adapter is not None and source_adapter is not document_input:
            raise ExtractionInputError(
                "서로 다른 추출 입력 어댑터 결과를 함께 전달할 수 없습니다.",
                reason="INVALID_DOCUMENT_INPUT",
            )
        source_adapter = document_input
        document_input = source_adapter.document_input
    if source_adapter is not None and (
        not isinstance(source_adapter, ExtractionInputAdapterResult)
        or source_adapter.status != "ready"
        or source_adapter.document_input.get("document_complete") is not True
        or source_adapter.document_input != document_input
    ):
        raise ExtractionInputError(
            "완전하고 일치하는 추출 입력 어댑터 결과가 필요합니다.",
            reason="INCOMPLETE_DOCUMENT",
        )
    if _requires_source_adapter(document_input) and source_adapter is None:
        raise ExtractionInputError(
            "어댑터 입력은 원문 복원 컨텍스트와 함께 전달해야 합니다.",
            reason="SOURCE_RESTORATION_REQUIRED",
        )

    api_key = os.getenv("GEMINI_API_KEY")

    if not api_key:
        raise ExtractionConfigError(
            "GEMINI_API_KEY가 설정되지 않았습니다.",
            reason="MISSING_API_KEY",
        )

    deadline = _parse_deadline(deadline_at)
    effective_return_margin_sec = (
        RETURN_MARGIN_SEC if return_margin_sec is None else return_margin_sec
    )

    # 프롬프트 중복 결합 제거
    full_instruction = system_instruction

    contents = serialize_gemini_input(document_input, adapted=source_adapter is not None)

    api_calls = 0
    usage_totals = {}
    usage_counts = {}
    retry_counts = {"server_error": 0, "output_regeneration": 0}
    call_type = "initial"
    selected_model = model_id or MODEL

    def metadata():
        known = usage_counts.get("input_tokens", 0)
        return {
            "model": selected_model if api_calls else None,
            "attempts": api_calls,
            "internal_retries": sum(retry_counts.values()),
            "retry_counts": dict(retry_counts),
            "usage": {key: round(value, 6) if key == "estimated_cost_usd" else value
                      for key, value in usage_totals.items()},
            "usage_observed_calls": dict(usage_counts),
            "usage_status": (
                "complete" if known == api_calls and api_calls
                else "partial" if known else "not_available"
            ),
        }

    def observe(outcome, exc=None, *, retry_type=None):
        if diagnostic_observer is not None:
            left = _seconds_left(deadline)
            diagnostic_observer(outcome, {
                **metadata(), "gemini_attempt_number": api_calls or None,
                "call_type": call_type, "next_retry_type": retry_type,
                "remaining_ms": max(0, int(left * 1000)) if left is not None else None,
            }, exc)

    def preserve_attempt_metadata(exc, _selected_model=None):
        exc.inference_metadata = metadata()
        observe("failed", exc)
        return exc

    def observe_json_repair(offset):
        observe("repaired_locally", OutputValidationError(
            "Extra closing brace removed", reason="INVALID_JSON",
            diagnostic=EvidenceDiagnostic(json_error_offset=offset),
        ))

    for attempt in range(MAX_ATTEMPTS):
        try:
            timeout_sec = _call_timeout_sec(
                deadline,
                return_margin_sec=effective_return_margin_sec,
            )
        except Exception as exc:
            preserve_attempt_metadata(exc)
            raise
        try:
            client = _make_client(api_key, timeout_sec)
        except Exception as exc:
            preserve_attempt_metadata(exc)
            raise

        start = time.perf_counter()

        try:
            print(
                f"Gemini API 호출 중... "
                f"({attempt + 1}/{MAX_ATTEMPTS})"
            )

            if call_type != "initial":
                retry_counts[call_type] += 1
            api_calls += 1
            response = client.models.generate_content(
                model=selected_model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=(
                        full_instruction + "\nRegenerate the entire JSON using the required schema. "
                        "Check every field and use only exact, uniquely locatable source quotes. "
                        "Do not infer missing evidence."
                        if retry_counts["output_regeneration"] else full_instruction
                    ),
                    response_mime_type="application/json",
                    temperature=0,
                ),
            )

        # 전송 타임아웃(httpx2.ReadTimeout 등) → EXECUTION_TIMEOUT
        # ConnectTimeout은 전송 오류이기도 하므로 반드시 먼저 처리한다.
        except _TIMEOUT_ERRORS as exc:
            raise preserve_attempt_metadata(ExecutionTimeoutError(
                "Gemini API 호출 시간이 초과되었습니다.",
                reason="CALL_TIMEOUT",
                retryable=True,
            ), selected_model) from exc

        # 연결 실패 등 전송 오류(httpx2.ConnectError 등) → INFERENCE_FAILED
        except _TRANSPORT_ERRORS as exc:
            raise preserve_attempt_metadata(InferenceError(
                "Gemini API 네트워크 연결에 실패했습니다.",
                reason="NETWORK_ERROR",
                retryable=True,
            ), selected_model) from exc

        except errors.ServerError as exc:
            elapsed = time.perf_counter() - start

            print(
                f"Gemini 서버 오류 "
                f"(시도 {attempt + 1}/{MAX_ATTEMPTS}, "
                f"{elapsed:.2f}초)"
            )

            if attempt == MAX_ATTEMPTS - 1:
                raise preserve_attempt_metadata(InferenceError(
                    f"Gemini 서버 오류: "
                    f"{MAX_ATTEMPTS}회 시도했지만 실패했습니다.",
                    reason="SERVER_ERROR",
                    retryable=True,
                ), selected_model) from exc

            wait_seconds = 2 ** attempt
            left = _seconds_left(deadline)

            if (
                left is not None
                and left - effective_return_margin_sec - wait_seconds <= 0
            ):
                raise preserve_attempt_metadata(ExecutionTimeoutError(
                    "재시도할 시간이 남지 않았습니다.",
                    reason="DEADLINE_EXCEEDED",
                    retryable=False,
                ), selected_model) from exc

            print(f"{wait_seconds}초 후 재시도...")
            observe("retry_scheduled", InferenceError("Server failure", reason="SERVER_ERROR"),
                    retry_type="server_error")
            call_type = "server_error"
            time.sleep(wait_seconds)
            continue

        except errors.ClientError as exc:
            raise preserve_attempt_metadata(_map_client_error(exc), selected_model) from exc

        except errors.APIError as exc:
            raise preserve_attempt_metadata(InferenceError(
                f"Gemini API 오류: "
                f"{getattr(exc, 'code', None)}",
                reason="API_ERROR",
                retryable=False,
            ), selected_model) from exc

        elapsed = time.perf_counter() - start

        usage = print_usage(response, elapsed)
        for key in ("input_tokens", "output_tokens", "thinking_tokens", "total_tokens", "estimated_cost_usd"):
            value = usage.get(key)
            if type(value) is int or (key == "estimated_cost_usd" and type(value) is float):
                usage_totals[key] = usage_totals.get(key, 0) + value
                usage_counts[key] = usage_counts.get(key, 0) + 1

        try:
            result = _process_response(
                response,
                document_input,
                example_id,
                source_adapter=source_adapter,
                hybrid=hybrid,
                debug_artifact_scope=debug_artifact_scope,
                on_json_repair=observe_json_repair,
            )
        except OutputValidationError as exc:
            if not _can_regenerate(exc):
                outcome = "not_recoverable"
            elif retry_counts["output_regeneration"] or api_calls >= MAX_ATTEMPTS:
                outcome = "retry_limit"
            else:
                left = _seconds_left(deadline)
                if left is not None and left - effective_return_margin_sec >= MIN_REGENERATION_SEC:
                    observe("retry_scheduled", exc, retry_type="output_regeneration")
                    call_type = "output_regeneration"
                    continue
                outcome = "insufficient_time"
            exc.inference_metadata = metadata()
            observe(outcome, exc)
            raise
        except EmptyResponseError as exc:
            raise preserve_attempt_metadata(exc)

        observe("succeeded")
        return result, metadata()

    raise InferenceError(
        "Gemini 정보 추출에 실패했습니다.",
        reason="UNKNOWN",
    )


# =========================================================
# 14. 기존 호환용 함수
# =========================================================

def extract_information(
    document_input,
    system_instruction,
    example_id="unknown",
    deadline_at=None,
    source_adapter=None,
    *,
    return_margin_sec=None,
    debug_artifact_scope=None,
):
    """기존 호환용: 결과만 반환한다."""

    result, _metadata = extract_information_with_metadata(
        document_input,
        system_instruction,
        example_id=example_id,
        deadline_at=deadline_at,
        source_adapter=source_adapter,
        return_margin_sec=return_margin_sec,
        debug_artifact_scope=debug_artifact_scope,
    )

    return result


# =========================================================
# 15. 직접 실행 테스트
# =========================================================

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    example_id = (
        sys.argv[1]
        if len(sys.argv) > 1
        else "multiple_schedules"
    )

    deadline_at = None

    if len(sys.argv) > 2:
        deadline_at = (
            datetime.now(timezone.utc)
            + timedelta(seconds=float(sys.argv[2]))
        )

    example = load_example(example_id)
    instruction = load_system_prompt()

    print("Gemini 정보 추출 테스트 시작...")
    print(f"테스트 문서: {example['example_id']}")
    print(f"사용 모델: {MODEL}")

    result = extract_information(
        document_input=example["input"],
        system_instruction=instruction,
        example_id=example["example_id"],
        deadline_at=deadline_at,
        debug_artifact_scope="synthetic_development",
    )

    save_success_output(
        result,
        example["example_id"],
        artifact_scope="synthetic_development",
    )

    print("\n========== 최종 추출 결과 ==========")

    print(
        json.dumps(
            result,
            ensure_ascii=False,
            indent=2,
        )
    )
