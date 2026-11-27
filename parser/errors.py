class ParserError(Exception):
    """사용자에게 그대로 보여줘도 안전한 메시지를 가진 파서 오류."""

    code = "PARSING_FAILED"
    default_reason = "PARSING_FAILED"

    def __init__(self, message: str, reason: str | None = None):
        super().__init__(message)
        self.reason = reason or self.default_reason


class OCRError(ParserError):
    """OCR 실행 자체가 실패한 경우."""

    code = "OCR_FAILED"
    default_reason = "OCR_EXECUTION_FAILED"


class OCRNoTextError(OCRError):
    """OCR을 정상 수행했지만 읽을 수 있는 텍스트가 없는 경우."""

    default_reason = "OCR_NO_TEXT"


class ParserTimeoutError(ParserError):
    """문서 처리의 전체 deadline 또는 OCR 호출 예산이 만료된 경우."""

    code = "EXECUTION_TIMEOUT"
    default_reason = "DEADLINE_EXCEEDED"
