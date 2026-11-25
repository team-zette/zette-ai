import os
import shutil
from pathlib import Path
from time import perf_counter

import pytesseract
from PIL import Image, UnidentifiedImageError
from pytesseract import Output

from parser.errors import OCRError, OCRNoTextError, ParserError, ParserTimeoutError

OCR_LANG = "kor+eng"


def configure_tesseract():
    """실제 OCR 실행 시 Tesseract 경로를 확인하고 설정한다."""
    tesseract_path = os.getenv("TESSERACT_CMD")

    if tesseract_path:
        if not Path(tesseract_path).is_file():
            raise OCRError(
                "TESSERACT_CMD에 지정된 실행 파일을 찾을 수 없습니다.",
                reason="TESSERACT_NOT_FOUND",
            )
    else:
        tesseract_path = shutil.which("tesseract")
        if not tesseract_path and os.name == "nt":
            default_path = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
            if default_path.is_file():
                tesseract_path = str(default_path)

    if not tesseract_path:
        raise OCRError(
            "Tesseract OCR을 찾을 수 없습니다. Tesseract를 설치하고 "
            "PATH 또는 TESSERACT_CMD 환경변수를 설정해 주세요.",
            reason="TESSERACT_NOT_FOUND",
        )

    pytesseract.pytesseract.tesseract_cmd = tesseract_path


def ocr_image_data(
    image: Image.Image,
    psm: int = 3,
    *,
    timeout_sec: float | None = None,
) -> dict:
    """Tesseract를 실행하고 단어 단위 OCR 결과를 반환한다.

    ``timeout_sec``은 이미 계산된 전체 작업의 잔여 시간이다. 호출자가
    전달하지 않으면 기존의 제한 없는 동작을 유지한다.
    """
    if timeout_sec is not None and (
        isinstance(timeout_sec, bool)
        or not isinstance(timeout_sec, (int, float))
        or timeout_sec <= 0
    ):
        raise ParserTimeoutError("OCR 호출에 사용할 시간이 남아 있지 않습니다.")

    kwargs = {
        "lang": OCR_LANG,
        "config": f"--psm {psm}",
        "output_type": Output.DICT,
    }
    if timeout_sec is not None:
        kwargs["timeout"] = timeout_sec

    try:
        return pytesseract.image_to_data(image, **kwargs)
    except pytesseract.TesseractNotFoundError as exc:
        raise OCRError(
            "Tesseract를 실행할 수 없습니다. "
            "설치 경로를 확인해 주세요.",
            reason="TESSERACT_NOT_FOUND",
        ) from exc
    except pytesseract.TesseractError as exc:
        raise OCRError(
            "OCR 실행 중 오류가 발생했습니다. "
            "Tesseract 설치 상태와 언어 데이터(kor, eng)를 "
            "확인해 주세요."
        ) from exc
    except RuntimeError as exc:
        if timeout_sec is not None and "timeout" in str(exc).lower():
            raise ParserTimeoutError("OCR 호출 시간이 초과되었습니다.") from exc
        raise OCRError(
            "OCR 실행 중 오류가 발생했습니다. "
            "Tesseract 실행 환경을 확인해 주세요."
        ) from exc
    except OSError as exc:
        raise OCRError(
            "OCR 실행 중 오류가 발생했습니다. "
            "Tesseract 실행 환경을 확인해 주세요."
        ) from exc




def _to_rgb(image: Image.Image) -> Image.Image:
    """투명 배경은 흰색 배경에 합성하여 RGB로 변환한다."""
    has_alpha = image.mode in ("RGBA", "LA") or (
        image.mode == "P" and "transparency" in image.info
    )
    if not has_alpha:
        return image.convert("RGB")
    rgba = image.convert("RGBA")
    background = Image.new("RGB", rgba.size, (255, 255, 255))
    background.paste(rgba, mask=rgba.split()[3])
    return background


def extract_image_text(
    file_path: str,
    *,
    deadline_at=None,
    return_margin_sec: float = 0.0,
) -> dict:
    """이미지에서 한글·영문 텍스트와 위치 정보를 추출한다."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"파일을 찾을 수 없습니다: {file_path}")

    from parser.deadline import parse_deadline, remaining_seconds

    deadline = parse_deadline(deadline_at)
    # 이미지 decode·색상 변환도 장시간 작업이 될 수 있으므로 시작 전에 확인한다.
    remaining_seconds(deadline, return_margin_sec=return_margin_sec)

    try:
        with Image.open(path) as img:
            img.load()
            if img.format not in ("PNG", "JPEG"):
                raise ParserError(
                    "지원하지 않는 이미지 형식입니다.",
                    reason="UNSUPPORTED_IMAGE_FORMAT",
                )
            image = _to_rgb(img)
    except (UnidentifiedImageError, OSError) as exc:
        raise ParserError(
            "이미지 파일이 손상되었거나 읽을 수 없습니다.",
            reason="CORRUPTED_FILE",
        ) from exc

    ocr_started = perf_counter()
    configure_tesseract()
    timeout_sec = remaining_seconds(
        deadline,
        return_margin_sec=return_margin_sec,
    )
    if timeout_sec is None:
        data = ocr_image_data(image)
    else:
        data = ocr_image_data(image, timeout_sec=timeout_sec)
    elapsed = perf_counter() - ocr_started
    ocr_duration_ms = max(1, int(elapsed * 1000 + 0.999999))
    blocks = []
    for i, text in enumerate(data["text"]):
        text = text.strip()
        if not text:
            continue
        x = data["left"][i]
        y = data["top"][i]
        w = data["width"][i]
        h = data["height"][i]
        blocks.append({
            "text": text,
            "bbox": [x, y, x + w, y + h],
            "confidence": float(data["conf"][i]),
        })

    if not blocks:
        raise OCRNoTextError(
            "OCR을 수행했지만 읽을 수 있는 텍스트를 찾지 못했습니다. "
            "이미지 품질이나 문서 내용을 확인해 주세요."
        )

    return {
        "page": 1,
        "coordinate_system": {
            "width": image.width, "height": image.height,
            "unit": "pixel", "space": "original_image",
        },
        "text": " ".join(block["text"] for block in blocks),
        "blocks": blocks,
        "ocr_duration_ms": ocr_duration_ms,
    }
