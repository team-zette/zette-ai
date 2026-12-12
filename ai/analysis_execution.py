"""문서 파싱·추출 결과를 현재 성공/실패 계약 봉투로 연결한다.

호출자는 백엔드가 보존하는 파일 메타데이터와 요청 식별자를 전달한다. 이 모듈은
원본 파일을 복사하거나 평가 자산으로 저장하지 않으며, AI 임시 산출물을 만들지
않는다. 부분 OCR 성공 계약은 입력 어댑터의 명시적 배포 게이트가 열렸을 때만
가능하다.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any, Mapping
from uuid import UUID, uuid4

from ai.extraction_errors import (
    EvidenceDiagnostic,
    ExecutionTimeoutError,
    ExtractionConfigError,
    ExtractionError,
    ExtractionInputError,
    InferenceError,
    OutputValidationError,
)
from ai.extraction_normalizer import FIELDS
from ai.omission_detection import is_not_found, missing_field_signals
from ai.gemini_extractor import MODEL, RETURN_MARGIN_SEC, extract_information_with_metadata
from ai.document_title import extract_document_title
from ai.document_statistics import build_document_statistics
from ai.result_contract import (
    build_deployed_success_envelope,
    build_deployed_failure_envelope,
    build_failure_envelope,
    build_legacy_failure_envelope,
    build_legacy_success_envelope,
    build_success_envelope,
)
from ai.versions import ANALYSIS_VERSION
from extraction import (
    ExtractionInputConfig,
    InputFailureKind,
    adapt_extraction_input,
    collect_verified_review_sources,
    map_input_failure,
)
from extraction.input_adapter import add_display_location_hints
from parser.deadline import parse_deadline, remaining_seconds
from parser.errors import ParserTimeoutError
from parser.document_parser import parse_document
from preprocessing import build_common_document


STAGES = (
    "input_validation",
    "parsing",
    "ocr",
    "preprocessing",
    "inference",
    "output_validation",
)


def _log_identifier(value: object) -> str | None:
    """Log only numeric BE identifiers and UUIDs, not arbitrary request strings."""
    if not isinstance(value, str):
        return None
    if len(value) <= 20 and value.isascii() and value.isdecimal():
        return value
    if len(value) == 36:
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return None


def _log_output_validation_failure(
    exc: OutputValidationError,
    stage: str,
    request_context: Mapping[str, Any],
    execution_id: str,
    *,
    outcome: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> None:
    diagnostic = asdict(exc.diagnostic or EvidenceDiagnostic())
    if diagnostic["field"] not in FIELDS:
        diagnostic["field"] = None
    logging.getLogger(__name__).warning(
        "ai_output_validation_failed %s",
        json.dumps({
            "analysis_job_id": _log_identifier(request_context.get("analysis_job_id")),
            "attempt_id": _log_identifier(request_context.get("attempt_id")),
            "ai_execution_id": execution_id,
            "failed_stage": stage,
            "validation_step": (
                "source_restoration" if exc.reason == "SOURCE_RESTORATION_FAILED"
                else "quote_matching" if exc.reason in {"QUOTE_NOT_IN_SOURCE", "INVALID_PARAGRAPH_INDEX"}
                else "schema" if exc.reason == "SCHEMA_MISMATCH"
                else "semantic_lint" if exc.reason == "LINT_FAILED"
                else "json_parsing" if exc.reason == "INVALID_JSON"
                else "cross_field_consistency" if exc.reason == "CROSS_FIELD_INCONSISTENT"
                else "output_validation"
            ),
            "error_code": exc.code,
            "reason": exc.reason,
            "recovery_outcome": outcome,
            **diagnostic,
            **({"cross_field_issues": [asdict(issue) for issue in exc.cross_field_issues]}
               if exc.cross_field_issues else {}),
            **(metadata or {}),
        }, separators=(",", ":")),
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _blank_stages() -> dict[str, dict[str, Any]]:
    return {stage: {"status": "not_started", "duration_ms": 0} for stage in STAGES}


def _is_supported_file(file_path: str) -> bool:
    path = Path(file_path)
    return path.is_file() and path.suffix.lower() in {
        ".pdf", ".docx", ".hwp", ".png", ".jpg", ".jpeg",
    }


def _duration_ms(start: float) -> int:
    elapsed = perf_counter() - start
    if elapsed <= 0:
        return 0
    return max(1, int(elapsed * 1000 + 0.999999))


def _has_partial_ocr_failure(parsed: Mapping[str, Any]) -> bool:
    for page in parsed.get("pages", []):
        if not isinstance(page, Mapping):
            continue
        warnings = page.get("ocr_warnings", [])
        if isinstance(warnings, list) and any(
            isinstance(warning, Mapping)
            and warning.get("type") == "PARTIAL_OCR_FAILURE"
            for warning in warnings
        ):
            return True
    return False


def _ocr_measurement(parsed: Mapping[str, Any]) -> tuple[bool, int]:
    file_type = parsed.get("file_type")
    attempted = file_type == "image" or any(
        page.get("ocr_attempted") is True
        for page in parsed.get("pages", [])
        if isinstance(page, Mapping)
    ) or _has_partial_ocr_failure(parsed)
    metrics = parsed.get("stage_metrics")
    duration = metrics.get("ocr_duration_ms") if isinstance(metrics, Mapping) else 0
    return attempted, duration if type(duration) is int and duration >= 0 else 0


def _failure_error(exc: Exception, stage: str) -> dict[str, Any]:
    if isinstance(exc, (ExecutionTimeoutError, ParserTimeoutError)):
        return {
            "category": "timeout",
            "code": "EXECUTION_TIMEOUT",
            "message": "AI 실행이 전달받은 실행 제한시간 안에 완료되지 못했습니다.",
            "retryable": getattr(exc, "retryable", True),
            "requires_reupload": False,
            "failed_stage": stage,
        }
    if isinstance(exc, OutputValidationError):
        return {
            "category": "output_validation",
            "code": "OUTPUT_VALIDATION_FAILED",
            "message": "추출 결과의 형식 또는 원문 근거를 검증하지 못했습니다.",
            "retryable": False,
            "requires_reupload": False,
            "failed_stage": stage,
        }
    if isinstance(exc, InferenceError):
        return {
            "category": "inference",
            "code": "INFERENCE_FAILED",
            "message": "AI 추출 호출을 완료하지 못했습니다.",
            "retryable": bool(getattr(exc, "retryable", False)),
            "requires_reupload": False,
            "failed_stage": stage,
        }
    if isinstance(exc, ExtractionInputError):
        return {
            "category": "input_validation",
            "code": "INPUT_VALIDATION_FAILED",
            "message": "분석 입력을 확인하지 못했습니다.",
            "retryable": False,
            "requires_reupload": True,
            "failed_stage": stage,
        }
    return {
        "category": "internal",
        "code": "INTERNAL_ERROR",
        "message": "분석 실행 중 내부 오류가 발생했습니다.",
        "retryable": False,
        "requires_reupload": False,
        "failed_stage": stage,
    }


def _metadata(
    *,
    started_at: datetime,
    started_monotonic: float,
    stages: dict[str, dict[str, Any]],
    inference_metadata: Mapping[str, Any] | None = None,
    failed: bool = False,
) -> dict[str, Any]:
    finished_at = _now()
    inference_metadata = inference_metadata or {}
    usage = inference_metadata.get("usage")
    usage = usage if isinstance(usage, Mapping) else {}
    attempts = inference_metadata.get("attempts", 0)
    model = inference_metadata.get("model")
    input_tokens = usage.get("input_tokens") if type(usage.get("input_tokens")) is int else None
    usage_status = inference_metadata.get("usage_status")
    if usage_status not in {"complete", "partial", "not_available"}:
        usage_status = "complete" if input_tokens is not None else "not_available"
    data: dict[str, Any] = {
        "analysis_version": ANALYSIS_VERSION,
        "gemini_model_id": model if isinstance(model, str) else None,
        "preprocessing_version": "0.1.0",
        "inference_call_count": attempts if isinstance(attempts, int) else 0,
        "usage_status": usage_status,
        "input_tokens": input_tokens,
        "started_at": _iso(started_at),
        "total_duration_ms": _duration_ms(started_monotonic),
        "stage_durations": stages,
    }
    if failed:
        data["failed_at"] = _iso(finished_at)
    else:
        data["completed_at"] = _iso(finished_at)
    return data


def _failure_envelope(
    *,
    request_context: Mapping[str, Any],
    file_metadata: Mapping[str, Any],
    error: Mapping[str, Any],
    started_at: datetime,
    started_monotonic: float,
    stages: dict[str, dict[str, Any]],
    inference_metadata: Mapping[str, Any] | None = None,
    current_contract_enabled: bool,
    deployed_contract_enabled: bool = False,
) -> dict[str, Any]:
    failed_stage = error["failed_stage"]
    if stages[failed_stage]["status"] == "not_started":
        stages[failed_stage] = {"status": "failed", "duration_ms": 0}
    if current_contract_enabled:
        builder = build_failure_envelope
    elif deployed_contract_enabled:
        builder = build_deployed_failure_envelope
    else:
        builder = build_legacy_failure_envelope
    return builder(
        request_context=request_context,
        file_metadata=file_metadata,
        error=error,
        execution_metadata=_metadata(
            started_at=started_at,
            started_monotonic=started_monotonic,
            stages=stages,
            inference_metadata=inference_metadata,
            failed=True,
        ),
    )


def execute_document_analysis(
    *,
    file_path: str,
    document_id: str,
    request_context: Mapping[str, Any],
    file_metadata: Mapping[str, Any],
    system_instruction: str,
    input_config: ExtractionInputConfig,
    deadline_at: str | datetime | None = None,
    return_margin_sec: float | None = None,
    example_id: str = "unknown",
    hybrid: bool = False,
    model_id: str | None = None,
    current_contract_enabled: bool = False,
    deployed_contract_enabled: bool = False,
) -> dict[str, Any]:
    """현재 구현 범위의 동기 실행 경로를 성공 또는 실패 봉투로 반환한다.

    ``current_contract_enabled``는 백엔드·프론트엔드가 0.2.0/1.1.0을 함께
    배포하기로 합의했을 때만 켠다. 기본값은 기존 외부 계약을 유지한다.

    재시도 횟수·반환 여유·실행 중 취소 방식은 Gemini 및 파서의 기존 설정을
    그대로 사용한다. 각 새 단계 전에는 같은 deadline 잔여 시간을 확인하며,
    만료된 뒤에는 새 단계나 모델 호출을 시작하지 않는다.
    """
    started_monotonic = perf_counter()
    execution_id = _log_identifier(request_context.get("ai_execution_id")) or str(uuid4())

    def observe_inference(outcome, metadata, exc):
        if isinstance(exc, OutputValidationError):
            _log_output_validation_failure(
                exc, "inference", request_context, execution_id, outcome=outcome, metadata=metadata,
            )
            exc.diagnostic_logged = True
            return
        logging.getLogger("uvicorn.error").info("ai_inference_attempt %s", json.dumps({
            "analysis_job_id": _log_identifier(request_context.get("analysis_job_id")),
            "attempt_id": _log_identifier(request_context.get("attempt_id")),
            "ai_execution_id": execution_id,
            "failed_stage": "inference" if exc is not None else None,
            "reason": exc.reason if isinstance(exc, ExtractionError) else None,
            "recovery_outcome": outcome,
            **metadata,
        }, separators=(",", ":")))
    started_at = _now()
    stages = _blank_stages()
    stage_start = perf_counter()
    current_stage = "input_validation"
    inference_metadata: Mapping[str, Any] | None = None
    inference_call_started = False
    try:
        if type(current_contract_enabled) is not bool:
            raise ExtractionInputError("current_contract_enabled는 불리언이어야 합니다.")
        if type(deployed_contract_enabled) is not bool:
            raise ExtractionInputError("Invalid deployed contract flag.")
        if current_contract_enabled and deployed_contract_enabled:
            raise ExtractionInputError("Conflicting contract flags.")

        effective_config = replace(
            input_config,
            partial_coverage_contract_enabled=(
                input_config.partial_coverage_contract_enabled and current_contract_enabled
            ),
        )
        effective_return_margin_sec = (
            RETURN_MARGIN_SEC if return_margin_sec is None else return_margin_sec
        )
        if not _is_supported_file(file_path):
            raise ExtractionInputError("분석할 수 있는 입력 파일이 필요합니다.")
        deadline = parse_deadline(deadline_at)
        remaining_seconds(deadline, return_margin_sec=effective_return_margin_sec)
        stages["input_validation"] = {"status": "completed", "duration_ms": _duration_ms(stage_start)}

        current_stage = "parsing"
        stage_start = perf_counter()
        parsed = parse_document(
            file_path,
            deadline_at=deadline,
            return_margin_sec=effective_return_margin_sec,
        )
        stages["parsing"] = {"status": "completed", "duration_ms": _duration_ms(stage_start)}
        if parsed.get("status") == "failure":
            adapted_failure = adapt_extraction_input(
                parsed,
                document_id=document_id,
                config=effective_config,
            )
            error = adapted_failure.failure or map_input_failure(InputFailureKind.PARSING)
            if parsed.get("error", {}).get("code") == "EXECUTION_TIMEOUT":
                error = {**error, "failed_stage": "parsing"}
            if error["failed_stage"] == "ocr":
                # OCR은 파서 내부에서 실행되지만 실패 계약에서는 파싱 다음 단계로
                # 보고한다. 이 중첩 구간 때문에 두 단계 시간은 겹칠 수 있다.
                stages["parsing"] = {
                    "status": "completed",
                    "duration_ms": stages["parsing"]["duration_ms"],
                }
            stages[error["failed_stage"]] = {
                "status": "failed",
                "duration_ms": stages["parsing"]["duration_ms"],
            }
            return _failure_envelope(
                request_context=request_context,
                file_metadata=file_metadata,
                error=error,
                started_at=started_at,
                started_monotonic=started_monotonic,
                stages=stages,
                current_contract_enabled=current_contract_enabled,
                deployed_contract_enabled=deployed_contract_enabled,
            )
        ocr_attempted, ocr_duration_ms = _ocr_measurement(parsed)
        ocr_duration_ms = min(ocr_duration_ms, stages["parsing"]["duration_ms"])
        if _has_partial_ocr_failure(parsed) and not effective_config.partial_coverage_contract_enabled:
            stages["ocr"] = {"status": "failed", "duration_ms": ocr_duration_ms}
            return _failure_envelope(
                request_context=request_context,
                file_metadata=file_metadata,
                error=map_input_failure(InputFailureKind.OCR),
                started_at=started_at,
                started_monotonic=started_monotonic,
                stages=stages,
                current_contract_enabled=current_contract_enabled,
                deployed_contract_enabled=deployed_contract_enabled,
            )
        if ocr_attempted:
            stages["ocr"] = {"status": "completed", "duration_ms": ocr_duration_ms}
        else:
            stages["ocr"] = {"status": "skipped", "duration_ms": 0}

        current_stage = "preprocessing"
        stage_start = perf_counter()
        remaining_seconds(deadline, return_margin_sec=effective_return_margin_sec)
        common_document = build_common_document(parsed)
        adapted = adapt_extraction_input(
            common_document,
            document_id=document_id,
            config=replace(effective_config, deadline_exceeded=False),
        )
        if adapted.status != "ready":
            error = adapted.failure or map_input_failure(InputFailureKind.PREPROCESSING)
            stages[error["failed_stage"]] = {
                "status": "failed",
                "duration_ms": _duration_ms(stage_start),
            }
            return _failure_envelope(
                request_context=request_context,
                file_metadata=file_metadata,
                error=error,
                started_at=started_at,
                started_monotonic=started_monotonic,
                stages=stages,
                current_contract_enabled=current_contract_enabled,
                deployed_contract_enabled=deployed_contract_enabled,
            )

        remaining_seconds(deadline, return_margin_sec=effective_return_margin_sec)
        stages["preprocessing"] = {
            "status": "completed",
            "duration_ms": _duration_ms(stage_start),
        }
        current_stage = "inference"
        stage_start = perf_counter()
        inference_call_started = True
        result, inference_metadata = extract_information_with_metadata(
            adapted,
            system_instruction,
            example_id=example_id,
            deadline_at=deadline,
            return_margin_sec=effective_return_margin_sec,
            source_adapter=adapted,
            hybrid=hybrid,
            model_id=model_id,
            diagnostic_observer=observe_inference,
        )
        fields = result.result["fields"] if hybrid else result["fields"]

        remaining_seconds(deadline, return_margin_sec=effective_return_margin_sec)
        stages["inference"] = {"status": "completed", "duration_ms": _duration_ms(stage_start)}
        current_stage = "output_validation"
        stage_start = perf_counter()
        signals = missing_field_signals(fields, adapted.document_input)
        if parsed.get("file_type") == "image" and parsed.get("result", {}).get("ocr_low_quality") is True:
            logging.getLogger(__name__).warning("ai_ocr_coverage_uncertain %s", json.dumps({
                "analysis_job_id": _log_identifier(request_context.get("analysis_job_id")),
                "attempt_id": _log_identifier(request_context.get("attempt_id")),
                "ai_execution_id": execution_id,
                "reason": "OCR_LOW_QUALITY",
                "unconfirmed_fields": [field for field in FIELDS if is_not_found(fields, field)],
            }, separators=(",", ":")))
        if signals:
            logging.getLogger(__name__).warning("ai_extraction_omission_suspected %s", json.dumps({
                "analysis_job_id": _log_identifier(request_context.get("analysis_job_id")),
                "attempt_id": _log_identifier(request_context.get("attempt_id")),
                "ai_execution_id": execution_id,
                "reason": ("ALL_NOT_FOUND_WITH_SOURCE_CANDIDATES"
                           if all(is_not_found(fields, field) for field in FIELDS)
                           else "FIELD_NOT_FOUND_WITH_SOURCE_CANDIDATES"),
                "candidate_input_indices": signals,
            }, separators=(",", ":")))
        output_stages = {
            **stages,
            "output_validation": {"status": "completed", "duration_ms": 0},
        }
        execution_metadata = _metadata(
            started_at=started_at,
            started_monotonic=started_monotonic,
            stages=output_stages,
            inference_metadata=inference_metadata,
        )
        review_sources = (
            collect_verified_review_sources({"fields": fields}, adapted)
            if current_contract_enabled else {}
        )
        add_display_location_hints(adapted, (item for items in fields.values() for item in items))
        add_display_location_hints(adapted, (source for sources in review_sources.values() for source in sources))
        if current_contract_enabled:
            envelope = build_success_envelope(
                request_context=request_context,
                file_metadata=file_metadata,
                fields=fields,
                document_input=adapted.document_input,
                review_sources=review_sources,
                execution_metadata=execution_metadata,
            )
        elif deployed_contract_enabled:
            document_title = None
            document_statistics = {
                "page_count": None,
                "table_count": None,
                "paragraph_count": None,
                "ocr_page_count": None,
            }

            try:
                candidate = extract_document_title(common_document)
                if (
                    isinstance(candidate, str)
                    and candidate.strip()
                    and len(candidate) <= 255
                ):
                    document_title = candidate.strip()
            except Exception as exc:
                logging.warning(
                    "Document title extraction failed: %s",
                    type(exc).__name__,
                )

            try:
                candidate_statistics = build_document_statistics(
                    parsed,
                    adapted.document_input,
                )

                if isinstance(candidate_statistics, Mapping):
                    for key in document_statistics:
                        value = candidate_statistics.get(key)

                        if type(value) is int and value >= 0:
                            document_statistics[key] = value
            except Exception as exc:
                logging.warning(
                    "Document statistics failed: %s",
                    type(exc).__name__,
                )

            envelope = build_deployed_success_envelope(
                request_context=request_context,
                file_metadata=file_metadata,
                fields=fields,
                execution_metadata=execution_metadata,
                document_title=document_title,
                document_statistics=document_statistics,
            )
        else:
            envelope = build_legacy_success_envelope(
                request_context=request_context,
                file_metadata=file_metadata,
                fields=fields,
                execution_metadata=execution_metadata,
            )
        remaining_seconds(
            deadline,
            return_margin_sec=effective_return_margin_sec,
        )
        output_duration_ms = _duration_ms(stage_start)
        envelope["execution_metadata"]["stage_durations"]["output_validation"] = {
            "status": "completed",
            "duration_ms": output_duration_ms,
        }
        envelope["execution_metadata"]["completed_at"] = _iso(_now())
        envelope["execution_metadata"]["total_duration_ms"] = _duration_ms(started_monotonic)
        return envelope
    except Exception as exc:
        failed_stage = current_stage
        if isinstance(exc, OutputValidationError) and not getattr(exc, "diagnostic_logged", False):
            _log_output_validation_failure(exc, failed_stage, request_context, execution_id)
        if isinstance(exc, ExtractionConfigError):
            # 모델 호출 전에 발견된 서비스 설정 오류는 추론 시도로 세지 않는다.
            failed_stage = "preprocessing"
        stages[failed_stage] = {"status": "failed", "duration_ms": _duration_ms(stage_start)}
        error_metadata = getattr(exc, "inference_metadata", None)
        if isinstance(error_metadata, Mapping):
            inference_metadata = error_metadata
        elif failed_stage == "inference" and inference_call_started and not isinstance(exc, ExtractionConfigError):
            # 실제 호출 수를 확인할 수 없는 예외는 호출 수를 추정하지 않는다.
            inference_metadata = {"attempts": 0, "model": None}
        return _failure_envelope(
            request_context=request_context,
            file_metadata=file_metadata,
            error=_failure_error(exc, failed_stage),
            started_at=started_at,
            started_monotonic=started_monotonic,
            stages=stages,
            inference_metadata=inference_metadata,
            current_contract_enabled=current_contract_enabled,
            deployed_contract_enabled=deployed_contract_enabled,
        )
