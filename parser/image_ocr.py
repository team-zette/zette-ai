

import os
import shutil
from pathlib import Path

import pytesseract
from PIL import Image, UnidentifiedImageError
from pytesseract import Output


def configure_tesseract():
    """환경에 맞는 Tesseract 실행 경로를 설정한다."""

    # 1순위: 사용자가 지정한 환경변수
    tesseract_path = os.getenv("TESSERACT_CMD")

    # 2순위: 시스템 PATH에 등록된 실행 파일
    if not tesseract_path:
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


configure_tesseract()

def extract_image_text(file_path: str) -> dict:
    """이미지에서 한글·영문 텍스트와 위치 정보를 추출한다."""

    path = Path(file_path)

    if not path.is_file():
        raise FileNotFoundError(f"파일을 찾을 수 없습니다: {file_path}")

    try:
        with Image.open(path) as image:
            image.load()

            if image.format not in ("PNG", "JPEG"):
                raise ValueError("지원하지 않는 이미지 형식입니다.")

            image = image.convert("RGB")

            data = pytesseract.image_to_data(
                image,
                lang="kor+eng",
                config="--psm 3",
                output_type=Output.DICT,
            )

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

    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError(
            "이미지 파일이 손상되었거나 읽을 수 없습니다."
        ) from exc
