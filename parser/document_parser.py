
import logging
from pathlib import Path

from parser.pdf_parser import extract_pdf_text
from parser.docx_parser import extract_docx_text
from parser.image_ocr import extract_image_text
from parser.hwp_parser import extract_hwp_text


logger = logging.getLogger(__name__)


def _has_text(result: dict) -> bool:
    """추출 결과에 실제 텍스트가 있는지 확인한다."""
    text = result.get("text", "")
    return isinstance(text, str) and bool(text.strip())


def _failure(code: str, message: str) -> dict:
    """공통 실패 응답을 생성한다."""
    return {
        "status": "failure",
        "error": {
            "code": code,
            "message": message,
        },
    }


def parse_document(file_path: str) -> dict:
    """파일 형식별 텍스트를 추출하고 실패 이유를 안전하게 반환한다."""

    path = Path(file_path)

    if not path.is_file():
        return _failure(
            "FILE_NOT_FOUND",
            "파일을 찾을 수 없습니다.",
        )

    extension = path.suffix.lower()

    supported_extensions = {
        ".pdf", ".docx", ".hwp",
        ".png", ".jpg", ".jpeg",
    }

    if extension not in supported_extensions:
        return _failure(
            "UNSUPPORTED_FILE_TYPE",
            "지원하지 않는 파일 형식입니다.",
        )

    try:
        # 1. PDF
        if extension == ".pdf":
            pages = extract_pdf_text(str(path))

            if not any(_has_text(page) for page in pages):
                return _failure(
                    "PARSING_FAILED",
                    "PDF에서 추출된 텍스트가 없습니다. "
                    "스캔 상태나 문서 내용을 확인해 주세요.",
                )

            return {
                "status": "success",
                "file_type": "pdf",
                "pages": pages,
            }

        # 2. DOCX
        if extension == ".docx":
            result = extract_docx_text(str(path))

            if not _has_text(result):
                return _failure(
                    "PARSING_FAILED",
                    "DOCX에서 추출된 텍스트가 없습니다. "
                    "문서 내용을 확인해 주세요.",
                )

            return {
                "status": "success",
                "file_type": "docx",
                "result": result,
            }

        # 3. HWP
        if extension == ".hwp":
            result = extract_hwp_text(str(path))

            if not _has_text(result):
                return _failure(
                    "PARSING_FAILED",
                    "HWP에서 추출된 텍스트가 없습니다. "
                    "문서 내용을 확인해 주세요.",
                )

            return {
                "status": "success",
                "file_type": "hwp",
                "result": result,
            }

        # 4. 이미지
        if extension in (".png", ".jpg", ".jpeg"):
            result = extract_image_text(str(path))

            if not _has_text(result):
                return _failure(
                    "OCR_FAILED",
                    "이미지에서 추출된 텍스트가 없습니다. "
                    "이미지 품질을 확인해 주세요.",
                )

            return {
                "status": "success",
                "file_type": "image",
                "result": result,
            }

    except FileNotFoundError:
        return _failure(
            "FILE_NOT_FOUND",
            "파일을 찾을 수 없습니다.",
        )

    except (ValueError, RuntimeError) as exc:
        # 내부 경로나 라이브러리 오류를 그대로 노출하지 않는다.
        # 알려진 오류 유형만 사용자용 메시지로 변환한다.
        message = str(exc)

        if (
            "tesseract" in message.lower()
            or "OCR 실행" in message
            or "OCR로 읽을 수 있는 텍스트" in message
        ):
            return _failure(
                "OCR_FAILED",
                "OCR 처리에 실패했습니다. "
                "이미지 품질 또는 OCR 실행 환경을 확인해 주세요.",
            )

        if "비밀번호로 보호된 PDF" in message:
            return _failure(
                "PARSING_FAILED",
                "비밀번호로 보호된 PDF는 분석할 수 없습니다.",
            )

        return _failure(
            "PARSING_FAILED",
            "파일을 읽거나 텍스트를 추출할 수 없습니다. "
            "파일 형식과 내용을 확인해 주세요.",
        )

    except Exception as exc:
        # 원본 파일 경로나 traceback 대신 예외 종류만 기록한다.
        logger.error(
            "문서 처리 중 예상하지 못한 오류가 발생했습니다 "
            "(확장자: %s, 예외 종류: %s)",
            extension,
            type(exc).__name__,
        )

        return _failure(
            "PARSING_FAILED",
            "문서 처리 중 예상하지 못한 오류가 발생했습니다.",
        )