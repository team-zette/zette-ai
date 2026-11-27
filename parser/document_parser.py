import logging
from pathlib import Path

from parser.pdf_parser import extract_pdf_text
from parser.docx_parser import extract_docx_text
from parser.image_ocr import extract_image_text
from parser.hwp_parser import extract_hwp_text
from parser.deadline import parse_deadline, remaining_seconds
from parser.errors import ParserError

logger = logging.getLogger(__name__)


def _has_text(result: dict) -> bool:
    """추출 결과에 실제 텍스트가 있는지 확인한다."""
    text = result.get("text", "")
    return isinstance(text, str) and bool(text.strip())


def _failure(code: str, message: str, reason: str | None = None) -> dict:
    """공통 실패 응답을 생성한다."""
    error = {"code": code, "message": message}
    if reason:
        error["reason"] = reason
    return {"status": "failure", "error": error}


def parse_document(
    file_path: str,
    *,
    deadline_at=None,
    return_margin_sec: float = 0.0,
) -> dict:
    """파일 형식별 텍스트를 추출하고 실패 이유를 안전하게 반환한다."""
    path = Path(file_path)
    if not path.is_file():
        return _failure("FILE_NOT_FOUND", "파일을 찾을 수 없습니다.")

    extension = path.suffix.lower()
    supported_extensions = {".pdf", ".docx", ".hwp", ".png", ".jpg", ".jpeg"}
    if extension not in supported_extensions:
        return _failure("UNSUPPORTED_FILE_TYPE", "지원하지 않는 파일 형식입니다.")

    try:
        deadline = parse_deadline(deadline_at)
        remaining_seconds(deadline, return_margin_sec=return_margin_sec)
        if extension == ".pdf":
            if deadline is None and return_margin_sec == 0.0:
                pages = extract_pdf_text(str(path))
            else:
                pages = extract_pdf_text(
                    str(path),
                    deadline_at=deadline,
                    return_margin_sec=return_margin_sec,
                )
            if not any(_has_text(page) for page in pages):
                if any(page.get("ocr_attempted") for page in pages):
                    return _failure(
                        "OCR_FAILED",
                        "OCR을 수행했지만 텍스트를 찾지 못했습니다. "
                        "스캔 상태나 문서 내용을 확인해 주세요.",
                        "OCR_NO_TEXT",
                    )
                return _failure(
                    "PARSING_FAILED",
                    "PDF에서 추출된 텍스트가 없습니다. 문서 내용을 확인해 주세요.",
                    "NO_TEXT_FOUND",
                )
            return {
                "status": "success",
                "file_type": "pdf",
                "pages": pages,
                "stage_metrics": {
                    "ocr_duration_ms": sum(
                        page.get("ocr_duration_ms", 0)
                        for page in pages
                        if isinstance(page, dict)
                        and type(page.get("ocr_duration_ms", 0)) is int
                    ),
                },
            }

        if extension == ".docx":
            result = extract_docx_text(str(path))
            remaining_seconds(deadline, return_margin_sec=return_margin_sec)
            if not _has_text(result):
                return _failure(
                    "PARSING_FAILED",
                    "DOCX에서 추출된 텍스트가 없습니다. 문서 내용을 확인해 주세요.",
                    "NO_TEXT_FOUND",
                )
            return {"status": "success", "file_type": "docx", "result": result}

        if extension == ".hwp":
            result = extract_hwp_text(str(path))
            remaining_seconds(deadline, return_margin_sec=return_margin_sec)
            if not _has_text(result):
                return _failure(
                    "PARSING_FAILED",
                    "HWP에서 추출된 텍스트가 없습니다. 문서 내용을 확인해 주세요.",
                    "NO_TEXT_FOUND",
                )
            return {"status": "success", "file_type": "hwp", "result": result}

        if extension in (".png", ".jpg", ".jpeg"):
            if deadline is None and return_margin_sec == 0.0:
                result = extract_image_text(str(path))
            else:
                result = extract_image_text(
                    str(path),
                    deadline_at=deadline,
                    return_margin_sec=return_margin_sec,
                )
            if not _has_text(result):
                return _failure(
                    "OCR_FAILED",
                    "OCR을 수행했지만 텍스트를 찾지 못했습니다. "
                    "이미지 품질을 확인해 주세요.",
                    "OCR_NO_TEXT",
                )
            return {
                "status": "success",
                "file_type": "image",
                "result": result,
                "stage_metrics": {
                    "ocr_duration_ms": result.get("ocr_duration_ms", 0),
                },
            }

    except FileNotFoundError:
        return _failure("FILE_NOT_FOUND", "파일을 찾을 수 없습니다.")

    except ParserError as exc:
        level = logging.WARNING if exc.__cause__ else logging.INFO
        logger.log(
            level,
            "파서 오류 (확장자: %s, 코드: %s, 사유: %s, 원인: %s)",
            extension,
            exc.code,
            exc.reason,
            type(exc.__cause__).__name__ if exc.__cause__ else "-",
        )
        return _failure(exc.code, str(exc), exc.reason)

    except (ValueError, RuntimeError) as exc:
        logger.warning(
            "분류되지 않은 파서 오류 (확장자: %s, 오류: %s)",
            extension,
            type(exc).__name__,
        )
        return _failure(
            "PARSING_FAILED",
            "파일을 읽거나 텍스트를 추출할 수 없습니다. "
            "파일 형식과 내용을 확인해 주세요.",
        )

    except Exception as exc:
        logger.error(
            "문서 처리 중 예상하지 못한 오류가 발생했습니다 "
            "(확장자: %s, 오류: %s)",
            extension,
            type(exc).__name__,
        )
        return _failure(
            "PARSING_FAILED", "문서 처리 중 예상하지 못한 오류가 발생했습니다."
        )
