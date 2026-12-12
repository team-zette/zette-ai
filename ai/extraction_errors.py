"""Gemini 정보 추출 단계의 오류 분류.

code는 연동 계약의 오류 코드와 맞춘다. category, failed_stage 같은
나머지 필드는 failure_result_contract.md 기준으로 연동 계층에서 채운다.

기존 코드·테스트와의 호환을 위해 ValueError / RuntimeError도 함께 상속한다.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class EvidenceDiagnostic:
    field: str | None = None
    item_index: int | None = None
    input_paragraph_index: int | None = None
    quote_length: int | None = None
    paragraph_length: int | None = None
    normalization_applied: bool | None = None
    candidate_count: int | None = None
    restoration_reason: str | None = None
    lint_rule_id: str | None = None
    schema_rule: str | None = None
    json_error_offset: int | None = None


@dataclass(frozen=True)
class CrossFieldDiagnostic:
    rule: str
    item_id: str | None
    related_item_ids: tuple[str, ...] = ()


class ExtractionError(Exception):
    code = "INTERNAL_ERROR"
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        reason: str | None = None,
        retryable: bool | None = None,
    ):
        super().__init__(message)
        self.reason = reason

        if retryable is not None:
            self.retryable = retryable


class ExtractionInputError(ExtractionError, ValueError):
    """입력 조건을 만족하지 않는 경우 (전체 문서 아님, 잘못된 마감시각 등)."""

    code = "INPUT_VALIDATION_FAILED"


class ExtractionConfigError(ExtractionError, RuntimeError):
    """API 키 누락·인증 오류 등 서비스 설정 문제."""

    code = "INTERNAL_ERROR"


class InferenceError(ExtractionError, RuntimeError):
    """Gemini 호출 실패 (서버 오류, 사용량 초과, 잘못된 요청 등)."""

    code = "INFERENCE_FAILED"


class EmptyResponseError(InferenceError, ValueError):
    """Gemini가 빈 응답을 반환한 경우."""

    code = "INFERENCE_FAILED"
    retryable = True


class ExecutionTimeoutError(ExtractionError, RuntimeError):
    """호출 시간초과 또는 작업 마감시각 초과."""

    code = "EXECUTION_TIMEOUT"


class OutputValidationError(ExtractionError, ValueError):
    """모델 출력이 스키마·원문 근거·일관성 검증을 통과하지 못한 경우."""

    code = "OUTPUT_VALIDATION_FAILED"

    def __init__(self, message: str, *, reason: str | None = None,
                 retryable: bool | None = None, diagnostic: EvidenceDiagnostic | None = None,
                 cross_field_issues: tuple[CrossFieldDiagnostic, ...] = ()):
        super().__init__(message, reason=reason, retryable=retryable)
        self.diagnostic = diagnostic
        self.cross_field_issues = cross_field_issues
