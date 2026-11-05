import os
import shutil
from pathlib import Path

import pytesseract
from PIL import Image, UnidentifiedImageError
from pytesseract import Output


def configure_tesseract():
    """실제 OCR 실행 시 Tesseract 경로를 확인하고 설정한다."""

    # 1순위: 사용자가 지정한 환경변수
    tesseract_path = os.getenv("TESSERACT_CMD")

    if tesseract_path:
        # 직접 지정한 경로는 실제 파일인지 바로 확인한다.
        if not Path(tesseract_path).is_file():
            raise RuntimeError(
                "TESSERACT_CMD 경로에 실행 파일이 없습니다: "
                f"{tesseract_path}"
            )
    else:
        # 2순위: 시스템 PATH에 등록된 실행 파일
        tesseract_path = shutil.which("tesseract")

        # 3순위: Windows 기본 설치 경로
        if not tesseract_path and os.name == "nt":
            default_path = Path(
                r"C:\Program Files\Tesseract-OCR\tesseract.exe"
            )
            if default_path.is_file():
                tesseract_path = str(default_path)

    if not tesseract_path:
        raise RuntimeError(
            "Tesseract OCR을 찾을 수 없습니다. "
            "Tesseract를 설치하고 PATH 또는 "
            "TESSERACT_CMD 환경변수를 설정해 주세요."
        )

    pytesseract.pytesseract.tesseract_cmd = tesseract_path


def _to_rgb(image: Image.Image) -> Image.Image:
    """RGB로 변환한다. 투명 배경은 흰색 배경에 합성한다."""

    has_alpha = image.mode in ("RGBA", "LA") or (
        image.mode == "P" and "transparency" in image.info
    )

    if not has_alpha:
        return image.convert("RGB")

    rgba = image.convert("RGBA")
    background = Image.new("RGB", rgba.size, (255, 255, 255))
    background.paste(rgba, mask=rgba.split()[3])
    return background


def extract_image_text(file_path: str) -> dict:
    """이미지에서 한글·영문 텍스트와 위치 정보를 추출한다."""

    path = Path(file_path)

    if not path.is_file():
        raise FileNotFoundError(
            f"파일을 찾을 수 없습니다: {file_path}"
        )

    # 1) 이미지 열기 구간
    # TesseractNotFoundError도 OSError의 하위 클래스이므로,
    # OCR 호출은 이 try 블록과 분리한다.
    try:
        with Image.open(path) as img:
            img.load()

            if img.format not in ("PNG", "JPEG"):
                raise ValueError(
                    "지원하지 않는 이미지 형식입니다."
                )

            image = _to_rgb(img)

    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError(
            "이미지 파일이 손상되었거나 읽을 수 없습니다."
        ) from exc

    # 2) OCR 구간: 실제 OCR 직전에만 Tesseract를 설정한다.
    configure_tesseract()

    try:
        data = pytesseract.image_to_data(
            image,
            lang="kor+eng",
            config="--psm 3",
            output_type=Output.DICT,
        )
    except pytesseract.TesseractNotFoundError as exc:
        raise RuntimeError(
            "Tesseract를 실행할 수 없습니다. "
            "설치 경로를 확인해 주세요."
        ) from exc
    except pytesseract.TesseractError as exc:
        raise RuntimeError(
            "OCR 실행 중 오류가 발생했습니다. "
            "Tesseract 설치 상태와 언어 데이터(kor, eng)를 "
            "확인해 주세요."
        ) from exc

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
        raise ValueError(
            "OCR로 읽을 수 있는 텍스트를 찾지 못했습니다. "
            "이미지 품질이나 문서 내용을 확인해 주세요."
        )

    return {
        "page": 1,
        "text": " ".join(block["text"] for block in blocks),
        "blocks": blocks,
    }