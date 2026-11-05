from pathlib import Path

import pymupdf
import pytesseract
from PIL import Image
from pytesseract import Output

from parser.image_ocr import configure_tesseract


OCR_SCALE = 2
MIN_IMAGE_AREA = 100
DUPLICATE_OVERLAP_RATIO = 0.5


def _overlap_ratio(box_a, box_b):
    """box_a 영역 중 box_b와 겹치는 비율을 계산한다."""
    a = pymupdf.Rect(box_a)
    b = pymupdf.Rect(box_b)

    intersection = a & b

    if intersection.is_empty or a.get_area() <= 0:
        return 0.0

    return intersection.get_area() / a.get_area()


def _is_duplicate(candidate, existing_blocks):
    """기존 텍스트 블록과 크게 겹치면 중복으로 판단한다."""
    return any(
        _overlap_ratio(
            candidate["bbox"],
            block["bbox"],
        ) > DUPLICATE_OVERLAP_RATIO
        for block in existing_blocks
    )


def _ocr_region(page, region):
    """PDF 지정 영역을 OCR하고 줄 단위 결과를 페이지 좌표로 반환한다."""

    pix = page.get_pixmap(
        matrix=pymupdf.Matrix(OCR_SCALE, OCR_SCALE),
        clip=region,
        alpha=False,
    )

    image = Image.frombytes(
        "RGB",
        (pix.width, pix.height),
        pix.samples,
    )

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

    # OCR 단어를 줄 단위로 묶는다.
    lines = {}

    for i, text in enumerate(data["text"]):
        text = text.strip()

        if not text:
            continue

        key = (
            data["block_num"][i],
            data["par_num"][i],
            data["line_num"][i],
        )

        x0 = region.x0 + data["left"][i] / OCR_SCALE
        y0 = region.y0 + data["top"][i] / OCR_SCALE
        x1 = x0 + data["width"][i] / OCR_SCALE
        y1 = y0 + data["height"][i] / OCR_SCALE

        if key not in lines:
            lines[key] = {
                "words": [text],
                "bbox": [x0, y0, x1, y1],
            }
        else:
            line = lines[key]
            line["words"].append(text)

            bx0, by0, bx1, by1 = line["bbox"]

            line["bbox"] = [
                min(bx0, x0),
                min(by0, y0),
                max(bx1, x1),
                max(by1, y1),
            ]

    return [
        {
            "text": " ".join(line["words"]),
            "bbox": line["bbox"],
        }
        for line in lines.values()
    ]


def extract_pdf_text(file_path: str) -> list[dict]:
    """PDF에서 일반 텍스트와 이미지 OCR 결과를 추출한다."""

    path = Path(file_path)

    if not path.is_file():
        raise FileNotFoundError(
            f"파일을 찾을 수 없습니다: {file_path}"
        )

    results = []
    tesseract_ready = False

    def run_ocr(page, region):
        """OCR이 처음 필요한 시점에만 Tesseract를 설정한다."""
        nonlocal tesseract_ready

        if not tesseract_ready:
            configure_tesseract()
            tesseract_ready = True

        return _ocr_region(page, region)

    try:
        with pymupdf.open(path) as document:

            if document.needs_pass:
                raise ValueError(
                    "비밀번호로 보호된 PDF입니다."
                )

            for page_number, page in enumerate(document, start=1):
                blocks = []

                # 1. PDF 일반 텍스트 추출
                for block in page.get_text("blocks"):
                    x0, y0, x1, y1, text, _block_no, block_type = block

                    if block_type != 0:
                        continue

                    if not isinstance(text, str) or not text.strip():
                        continue

                    blocks.append({
                        "text": text.strip(),
                        "bbox": [x0, y0, x1, y1],
                    })

                has_native_text = bool(blocks)

                # 2. 이미지 영역 탐지
                image_regions = []
                seen_regions = set()

                for image_info in page.get_image_info():

                    # 이미지 영역과 PDF 페이지 영역의 교집합
                    region = (
                        pymupdf.Rect(image_info["bbox"])
                        & page.rect
                    )

                    # 페이지 밖 이미지 또는 빈 영역 제외
                    if region.is_empty:
                        continue

                    # 너무 작은 장식용 이미지 제외
                    if region.get_area() < MIN_IMAGE_AREA:
                        continue

                    # 동일한 이미지 영역 중복 OCR 방지
                    region_key = tuple(
                        round(value, 2)
                        for value in region
                    )

                    if region_key in seen_regions:
                        continue

                    seen_regions.add(region_key)
                    image_regions.append(region)

                # 3. 이미지 영역 OCR
                if image_regions:
                    for region in image_regions:
                        ocr_blocks = run_ocr(
                            page,
                            region,
                        )

                        for ocr_block in ocr_blocks:
                            # 기존 텍스트 및 앞선 OCR 결과와
                            # 크게 겹치는 경우 중복으로 판단
                            if not _is_duplicate(
                                ocr_block,
                                blocks,
                            ):
                                blocks.append(ocr_block)

                # 4. 텍스트와 이미지가 모두 없는 경우
                # 페이지 전체 OCR 시도
                elif not has_native_text:
                    blocks.extend(
                        run_ocr(page, page.rect)
                    )

                # 5. 페이지 내 대략적인 읽기 순서 정렬
                blocks.sort(
                    key=lambda block: (
                        block["bbox"][1],
                        block["bbox"][0],
                    )
                )

                results.append({
                    "page": page_number,
                    "text": "\n".join(
                        block["text"]
                        for block in blocks
                    ),
                    "blocks": blocks,
                })

    except pymupdf.FileDataError as exc:
        raise ValueError(
            "PDF 파일이 손상되었거나 읽을 수 없습니다."
        ) from exc

    except (FileNotFoundError, ValueError, RuntimeError):
        raise

    except Exception as exc:
        raise RuntimeError(
            f"PDF 텍스트 추출에 실패했습니다: {exc}"
        ) from exc

    return results
