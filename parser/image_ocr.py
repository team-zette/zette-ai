import os
import shutil
from pathlib import Path
from time import perf_counter

import pytesseract
from PIL import Image, ImageOps, UnidentifiedImageError
from pytesseract import Output

from parser.errors import OCRError, OCRNoTextError, ParserError, ParserTimeoutError
from parser.large_image_ocr import refine_large_image
from parser.ocr_layout import _intersection, image_lines, join_wrapped_lines, reading_order, reconcile_lines
from parser.ocr_regions import choose_region_line, condition_continuation, read_region, select_regions

OCR_LANG = "kor+eng"
MAX_CONTRAST_PASS_PIXELS = 4_000_000
CONTRAST_PASS_SECONDS = 3.0
MAX_REGION_PASSES = 6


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
    lang: str = OCR_LANG,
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
        "lang": lang,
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


def _has_colored_regions(image: Image.Image) -> bool:
    with image.resize((64, 64), Image.Resampling.BOX) as preview:
        pixels = list(preview.get_flattened_data() if hasattr(preview, "get_flattened_data") else preview.getdata())
    return sum(max(pixel) - min(pixel) >= 45 for pixel in pixels) >= .025 * len(pixels)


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
            try:
                display_orientation_verified = img.getexif().get(274, 1) == 1
            except (OSError, SyntaxError, TypeError, ValueError):
                display_orientation_verified = False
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
    lines, cuts = image_lines(data, *image.size)
    pass_count = 1
    conflicts = []
    available = remaining_seconds(deadline, return_margin_sec=return_margin_sec)
    large_image = image.width * image.height > MAX_CONTRAST_PASS_PIXELS
    if large_image and (available is None or available >= CONTRAST_PASS_SECONDS + 1):
        lines, extra_passes = refine_large_image(
            image, lines, ocr_image_data, perf_counter() + CONTRAST_PASS_SECONDS,
            max_pixels=MAX_CONTRAST_PASS_PIXELS, max_passes=MAX_REGION_PASSES,
        )
        pass_count += extra_passes
    elif not large_image and (available is None or available >= CONTRAST_PASS_SECONDS + 1):
        supplemental_deadline = perf_counter() + CONTRAST_PASS_SECONDS
        regions = select_regions(image, lines)
        for region in regions[:MAX_REGION_PASSES]:
            remaining = remaining_seconds(deadline, return_margin_sec=return_margin_sec)
            budget = supplemental_deadline - perf_counter()
            if remaining is not None:
                budget = min(budget, remaining - 1)
            if budget <= 0:
                break
            pass_count += 1
            try:
                alternatives = read_region(image, region, ocr_image_data, budget)
            except (OCRError, ParserTimeoutError):
                continue
            if region.kind == "header":
                lines.extend(line for line in alternatives if line.confidence >= 85
                             and not any(all(_intersection(line, existing)) for existing in lines))
                continue
            original = lines[region.index]
            chosen, conflict = choose_region_line(original, alternatives, region.kind)
            if region.kind == "condition" and conflict is None:
                chosen = condition_continuation(chosen, alternatives, lines) or chosen
            lines[region.index] = chosen
            if conflict is not None:
                conflicts.append((chosen, conflict))
        budget = supplemental_deadline - perf_counter()
        if budget > 0 and not regions and len(lines) >= 8 and len(cuts) >= 2 and _has_colored_regions(image):
            pass_count += 1
            # This profile separates dark type from colored backgrounds without
            # resizing or moving the raster, so all boxes stay in original pixels.
            with ImageOps.grayscale(image).point(lambda value: 0 if value < 110 else 255) as contrast:
                try:
                    alternate = ocr_image_data(contrast, psm=12, timeout_sec=budget)
                except (OCRError, ParserTimeoutError):
                    pass  # The original pass is usable. The overall deadline still applies.
                else:
                    supplemental, _ = image_lines(alternate, *image.size)
                    lines = reconcile_lines(lines, supplemental, conflicts=conflicts)
    remaining_seconds(deadline, return_margin_sec=return_margin_sec)
    lines = join_wrapped_lines(reading_order(lines, cuts, image.width))
    blocks = [{"text": line.text, "bbox": list(line.bbox), "confidence": line.confidence} for line in lines]
    elapsed = perf_counter() - ocr_started
    ocr_duration_ms = max(1, int(elapsed * 1000 + 0.999999))

    if not blocks:
        raise OCRNoTextError(
            "OCR을 수행했지만 읽을 수 있는 텍스트를 찾지 못했습니다. "
            "이미지 품질이나 문서 내용을 확인해 주세요."
        )

    warnings = []
    for original, alternative in conflicts:
        index = next((i for i, line in enumerate(lines) if original.text in line.text
                      and all(_intersection(original, line))), None)
        if index is not None:
            warnings.append({
                "type": "NUMERIC_CONFLICT", "source_refs": [f"result.blocks[{index}]"],
                "native_text": original.text, "ocr_text": alternative.text,
            })
    return {
        "page": 1,
        "display_orientation_verified": display_orientation_verified,
        "coordinate_system": {
            "width": image.width, "height": image.height,
            "unit": "pixel", "space": "original_image",
        },
        "text": " ".join(block["text"] for block in blocks),
        "blocks": blocks,
        "ocr_duration_ms": ocr_duration_ms,
        "ocr_pass_count": pass_count,
        **({"ocr_warnings": warnings} if warnings else {}),
        "ocr_low_quality": bool(lines) and (
            sum(line.confidence < 65 for line in lines) >= .25 * len(lines)
            or sum(line.confidence * len(line.text) for line in lines)
            < 72 * sum(len(line.text) for line in lines)
        ),
    }
