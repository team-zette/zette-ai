
from pathlib import Path

from parser.pdf_parser import extract_pdf_text
from parser.docx_parser import extract_docx_text
from parser.image_ocr import extract_image_text
from parser.hwp_parser import extract_hwp_text


def parse_document(file_path: str) -> dict:
    """파일 형식에 맞게 텍스트를 추출하고 오류를 안전하게 반환한다."""

    path = Path(file_path)

    try:
        if not path.is_file():
            raise FileNotFoundError("파일이 존재하지 않습니다.")

        extension = path.suffix.lower()

        if extension == ".pdf":
            result = extract_pdf_text(str(path))
            return {
                "status": "success",
                "file_type": "pdf",
                "pages": result,
            }

        if extension == ".docx":
            result = extract_docx_text(str(path))
            return {
                "status": "success",
                "file_type": "docx",
                "result": result,
            }
        if extension == ".hwp":
            result = extract_hwp_text(str(path))
            return {
                "status": "success",
                "file_type": "hwp",
                "result": result,
            }

        

        if extension in (".png", ".jpg", ".jpeg"):
            result = extract_image_text(str(path))
            return {
                "status": "success",
                "file_type": "image",
                "result": result,
            }

        return {
            "status": "failure",
            "error": {
                "code": "UNSUPPORTED_FILE_TYPE",
                "message": "지원하지 않는 파일 형식입니다.",
            },
        }

    except FileNotFoundError:
        return {
            "status": "failure",
            "error": {
                "code": "FILE_NOT_FOUND",
                "message": "파일을 찾을 수 없습니다.",
            },
        }

    except (ValueError, RuntimeError):
        return {
            "status": "failure",
            "error": {
                "code": "PARSING_FAILED",
                "message": "파일을 읽거나 텍스트를 추출할 수 없습니다.",
            },
        }
