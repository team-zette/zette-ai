"""원문 근거를 보존하는 추출 입력과 규칙 기반 처리."""

from extraction.input_adapter import (
    ExtractionInputAdapterResult,
    ExtractionInputConfig,
    InputFailureKind,
    PreprocessingMode,
    SourceRestorationError,
    adapt_extraction_input,
    collect_verified_review_sources,
    map_input_failure,
    restore_extraction_sources,
)

__all__ = [
    "ExtractionInputAdapterResult",
    "ExtractionInputConfig",
    "InputFailureKind",
    "PreprocessingMode",
    "SourceRestorationError",
    "adapt_extraction_input",
    "collect_verified_review_sources",
    "map_input_failure",
    "restore_extraction_sources",
]
