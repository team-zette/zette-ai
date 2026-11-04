
from pathlib import Path

import pymupdf
import pytesseract
from PIL import Image
from pytesseract import Output

from parser.image_ocr import extract_image_text


def extract_pdf_text(file_path: str) -> list[dict]:
    """PDF에서 페이지별 텍스트와 위치 정보를 추출한다.

    텍스트가 없는 페이지는 OCR로 처리한다.
    """
    path = Path(file_path)

    if not path.is_file():
        raise FileNotFoundError(f"파일을 찾을 수 없습니다: {file_path}")

    results = []

    try:
        with pymupdf.open(path) as document:
            if document.needs_pass:
                raise ValueError("비밀번호로 보호된 PDF입니다.")

            for page_number, page in enumerate(document, start=1):
                blocks = []
                is_ocr = False

                for block in page.get_text("blocks"):
                    x0, y0, x1, y1, text, *_ = block

                    if not isinstance(text, str) or not text.strip():
                        continue

                    blocks.append({
                        "text": text.strip(),
                        "bbox": [x0, y0, x1, y1],
                    })

                # 텍스트가 없는 페이지는 OCR 수행
                if not blocks:
                    is_ocr = True
                    pix = page.get_pixmap(
                        matrix=pymupdf.Matrix(2, 2),
                        alpha=False,
                    )

                    image = Image.frombytes(
                        "RGB",
                        (pix.width, pix.height),
                        pix.samples,
                    )

                    data = pytesseract.image_to_data(
                        image,
                        lang="kor+eng",
                        config="--psm 3",
                        output_type=Output.DICT,
                    )

                    for i, text in enumerate(data["text"]):
                        text = text.strip()

                        if not text:
                            continue

                        x = data["left"][i] / 2
                        y = data["top"][i] / 2
                        w = data["width"][i] / 2
                        h = data["height"][i] / 2

                        blocks.append({
                            "text": text,
                            "bbox": [x, y, x + w, y + h],
                        })

                results.append({
                    "page": page_number,
                    "text": (
                        " ".join(block["text"] for block in blocks)
                        if is_ocr
                        else "\n".join(block["text"] for block in blocks)
                    ),
                    "blocks": blocks,
                })

    except (FileNotFoundError, ValueError):
        raise
    except Exception as exc:
        raise RuntimeError(
            f"PDF 텍스트 추출에 실패했습니다: {exc}"
        ) from exc

    return results