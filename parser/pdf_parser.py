from collections import Counter
from dataclasses import replace
from difflib import SequenceMatcher
from pathlib import Path
from math import ceil, sqrt
import re
from time import perf_counter

import pymupdf
from PIL import Image

from parser.errors import OCRError, ParserError
from parser.deadline import parse_deadline, remaining_seconds
from parser.image_ocr import configure_tesseract, ocr_image_data
from parser.large_image_ocr import refine_large_image
from parser.ocr_layout import image_lines, reading_order
from extraction.date_context import schedule_label
from extraction.date_rules import EXPRESSION


OCR_SCALE = 2
COVER_OCR_SCALE = 3

MIN_IMAGE_AREA = 100
IMAGE_DOMINANCE_RATIO = 0.45
MAX_NATIVE_CHARS_FOR_FULL_OCR = 180
MAX_TILED_OCR_PIXELS = 5_000_000
TILED_REGION_OCR_SECONDS = 1.5
TILED_REGION_OCR_PASSES = 2

DUPLICATE_OVERLAP_RATIO = 0.5
TEXT_SIMILARITY_RATIO = 0.95
MIN_CONTAINED_LENGTH = 4
BLANK_CONTRAST_THRESHOLD = 24


def _overlap_ratio(box_a, box_b):
    a = pymupdf.Rect(box_a)
    b = pymupdf.Rect(box_b)
    intersection = a & b

    if intersection.is_empty or a.get_area() <= 0:
        return 0.0

    return intersection.get_area() / a.get_area()


def _normalize_text(text: str) -> str:
    return "".join(
        ch for ch in text.casefold() if ch.isalnum()
    )


def _numbers(text: str) -> Counter:
    return Counter(
        re.findall(r"\d+", text.replace(",", ""))
    )


def _texts_match(text_a: str, text_b: str) -> bool:
    a = _normalize_text(text_a)
    b = _normalize_text(text_b)

    if not a or not b:
        return False

    if a == b:
        return True

    if _numbers(text_a) != _numbers(text_b):
        return False

    return (
        SequenceMatcher(None, a, b).ratio()
        >= TEXT_SIMILARITY_RATIO
    )


def _is_duplicate(candidate, existing_blocks):
    candidate_text = _normalize_text(candidate["text"])

    for block in existing_blocks:
        overlap = max(
            _overlap_ratio(
                candidate["bbox"], block["bbox"]
            ),
            _overlap_ratio(
                block["bbox"], candidate["bbox"]
            ),
        )

        if overlap <= DUPLICATE_OVERLAP_RATIO:
            continue

        existing_text = _normalize_text(block["text"])

        if _texts_match(
            candidate["text"], block["text"]
        ):
            return True

        if (
            len(candidate_text) >= MIN_CONTAINED_LENGTH
            and candidate_text in existing_text
            and not (
                _numbers(candidate["text"])
                - _numbers(block["text"])
            )
        ):
            return True

    return False


def _to_page_space(page, bbox):
    rect = pymupdf.Rect(bbox)

    if page.rotation:
        rect = rect * page.rotation_matrix

    return rect & page.rect


def _render_region(page, region, scale=OCR_SCALE):
    pix = page.get_pixmap(
        matrix=pymupdf.Matrix(scale, scale),
        clip=region,
        alpha=False,
    )

    if pix.width <= 0 or pix.height <= 0:
        raise ParserError(
            "PDF 이미지 영역을 렌더링할 수 없습니다.",
            reason="INVALID_RENDER_REGION",
        )

    return Image.frombytes(
        "RGB",
        (pix.width, pix.height),
        pix.samples,
    )


def _is_blank(image: Image.Image) -> bool:
    low, high = image.convert("L").getextrema()
    return (
        high - low
    ) < BLANK_CONTRAST_THRESHOLD


def _ocr_quality(data: dict) -> float:
    scores = []

    for word, conf in zip(
        data["text"], data["conf"]
    ):
        if not word.strip():
            continue

        try:
            confidence = float(conf)
        except (TypeError, ValueError):
            continue

        if confidence >= 0:
            scores.append(
                (
                    confidence,
                    max(1, len(word.strip())),
                )
            )

    if not scores:
        return -1.0

    return (
        sum(c * n for c, n in scores)
        / sum(n for _, n in scores)
    )


def _group_lines(
    data: dict,
    region,
    image_size=None,
    flipped=False,
    scale=OCR_SCALE,
    page=None,
    structured=False,
    refine_lines=None,
    link_schedule=False,
):
    if structured:
        # Reuse image layout in raster space before projecting to PDF points.
        # Only whole raster-only pages use this path. Mixed pages retain the
        # original OCR/native block representation for overlap checks.
        # Korean word boxes can overlap or start left of a preceding token.
        # Keep the recognition order within each engine line.
        lines, cuts = image_lines(data, *image_size, preserve_word_order=True)
        if refine_lines is not None:
            lines = refine_lines(lines)
        blocks = []
        ordered = reading_order(lines, cuts, image_size[0])
        if link_schedule:
            ordered = _link_schedule_lines(ordered, cuts)
        for line in ordered:
            left, top, right, bottom = line.bbox
            if flipped:
                width, height = image_size
                left, top, right, bottom = width - right, height - bottom, width - left, height - top
            bbox = pymupdf.Rect(
                region.x0 + left / scale, region.y0 + top / scale,
                region.x0 + right / scale, region.y0 + bottom / scale,
            ) & region
            if page is not None and page.rotation:
                bbox = bbox * page.derotation_matrix
            blocks.append({"text": line.text, "bbox": list(bbox), "source": "ocr"})
        return blocks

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

        left = data["left"][i]
        top = data["top"][i]
        width = data["width"][i]
        height = data["height"][i]

        if flipped:
            img_width, img_height = image_size
            left = img_width - (left + width)
            top = img_height - (top + height)

        x0 = region.x0 + left / scale
        y0 = region.y0 + top / scale
        x1 = x0 + width / scale
        y1 = y0 + height / scale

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

    results = []
    for line in lines.values():
        bbox = pymupdf.Rect(line["bbox"])
        if page is not None and page.rotation:
            bbox = bbox * page.derotation_matrix
        results.append({
            "text": " ".join(line["words"]),
            "bbox": list(bbox),
            "source": "ocr",
        })
    return results


def _is_image_dominant(
    page,
    image_regions,
    native_blocks,
):
    """이미지 중심이고 네이티브 텍스트가 적은 페이지인지 판단한다."""
    if not image_regions:
        return False

    page_area = page.rect.get_area()

    if page_area <= 0:
        return False

    # 겹친 이미지 면적을 합산하면 과대평가할 수 있으므로
    # 가장 큰 단일 이미지의 면적을 기준으로 판단한다.
    largest_image_area = max(
        region.get_area()
        for region in image_regions
    )

    native_char_count = sum(
        len(block["text"].strip())
        for block in native_blocks
    )

    return (
        largest_image_area / page_area
        >= IMAGE_DOMINANCE_RATIO
        and native_char_count
        <= MAX_NATIVE_CHARS_FOR_FULL_OCR
    )


def _is_tiled_scan(page_rect, image_regions):
    """Detect contiguous image bands that together cover a scanned page."""
    if len(image_regions) < 3:
        return False
    for axis in (0, 1):
        cross = 1 - axis
        extent = page_rect[axis + 2] - page_rect[axis]
        span = page_rect[cross + 2] - page_rect[cross]
        if extent <= 0 or span <= 0:
            continue
        tolerance = min(3, extent * .01)
        bands = sorted((rect for rect in image_regions
                        if rect[cross + 2] - rect[cross] >= .9 * span
                        and rect[axis + 2] - rect[axis] <= .35 * extent),
                       key=lambda rect: rect[axis])
        if len(bands) < 3:
            continue
        start = end = bands[0][axis]
        for band in bands:
            if band[axis] > end + tolerance:
                start = band[axis]
            end = max(end, band[axis + 2])
            if end - start >= .9 * extent:
                return True
    return False


def _tiled_ocr_scale(page_rect):
    scale = min(COVER_OCR_SCALE, sqrt(MAX_TILED_OCR_PIXELS / page_rect.get_area()))
    # Pixmap dimensions round outwards at the page edges.
    if (ceil(page_rect.width * scale) + 1) * (ceil(page_rect.height * scale) + 1) > MAX_TILED_OCR_PIXELS:
        scale *= .99
    return scale


def _link_schedule_lines(lines, cuts):
    """Keep a standalone schedule label next to its date in OCR raster space."""
    linked = {}
    for index, label in enumerate(lines):
        if not schedule_label(label.text):
            continue
        lx, lt, _, lb = label.bbox
        if len(label.words) > 1 and label.words[0].text in {"@", "•", "·", "*", "ㆍ"}:
            lx = label.words[1].bbox[0]
        below = [
            (other_index, line) for other_index, line in enumerate(lines)
            if -.25 * label.height <= line.bbox[1] - lb <= 1.25 * label.height
            and line.bbox[1] >= lt + .6 * label.height
            and abs(line.bbox[0] - lx) <= 1.15 * label.height
            and not any(min(lx, line.bbox[0]) < cut < max(lx, line.bbox[0]) for cut in cuts)
        ]
        if not below:
            continue
        other_index, line = min(below, key=lambda item: item[1].bbox[1])
        if EXPRESSION.fullmatch(line.text) and sum(
            abs(other.bbox[1] - line.bbox[1]) < .4 * label.height for _, other in below
        ) == 1:
            linked[index] = other_index
    targets = list(linked.values())
    if len(set(targets)) != len(targets):
        return lines
    result = []
    for index, label in enumerate(lines):
        if index in linked:
            date_line = lines[linked[index]]
            a, b = label.bbox, date_line.bbox
            bbox = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
            result.append(replace(label, text=f"{label.text} {date_line.text}", bbox=bbox, words=()))
        elif index not in targets:
            result.append(label)
    return result


def _detect_numeric_conflicts(
    native_blocks,
    ocr_blocks,
):
    """같은 위치에서 서로 다른 숫자가 발견되면 경고를 남긴다."""
    warnings = []

    for ocr_block in ocr_blocks:
        ocr_numbers = _numbers(
            ocr_block["text"]
        )

        if not ocr_numbers:
            continue

        for native_block in native_blocks:
            overlap = max(
                _overlap_ratio(
                    ocr_block["bbox"],
                    native_block["bbox"],
                ),
                _overlap_ratio(
                    native_block["bbox"],
                    ocr_block["bbox"],
                ),
            )

            if overlap <= DUPLICATE_OVERLAP_RATIO:
                continue

            native_numbers = _numbers(
                native_block["text"]
            )

            if (
                native_numbers
                and native_numbers != ocr_numbers
            ):
                warnings.append({
                    "type": "NUMERIC_CONFLICT",
                    "native_text": native_block["text"],
                    "ocr_text": ocr_block["text"],
                })

    return warnings


def extract_pdf_text(
    file_path: str,
    *,
    deadline_at=None,
    return_margin_sec: float = 0.0,
) -> list[dict]:
    path = Path(file_path)

    if not path.is_file():
        raise FileNotFoundError(
            f"파일을 찾을 수 없습니다: {file_path}"
        )

    deadline = parse_deadline(deadline_at)
    # PDF open 자체도 파일 크기에 따라 유의미한 시간이 걸릴 수 있다.
    remaining_seconds(deadline, return_margin_sec=return_margin_sec)
    results = []
    tesseract_ready = False

    def invoke_ocr(image, *, psm):
        """기존 OCR 호출 형태를 보존하면서 deadline이 있을 때만 timeout을 준다."""
        timeout_sec = remaining_seconds(
            deadline,
            return_margin_sec=return_margin_sec,
        )
        if timeout_sec is None:
            if psm == 3:
                return ocr_image_data(image)
            return ocr_image_data(image, psm=psm)
        return ocr_image_data(image, psm=psm, timeout_sec=timeout_sec)

    def run_ocr(
        page,
        region,
        page_state,
        psm=3,
        scale=OCR_SCALE,
        structured=False,
        adaptive=False,
    ):
        nonlocal tesseract_ready

        remaining_seconds(
            deadline,
            return_margin_sec=return_margin_sec,
        )

        image = _render_region(
            page, region, scale
        )

        if _is_blank(image):
            image.close()
            return []

        page_state["ocr_attempted"] = True
        ocr_started = perf_counter()

        try:
            if not tesseract_ready:
                configure_tesseract()
                tesseract_ready = True

            # 기존 PSM 3 호출 방식은 유지한다.
            data = invoke_ocr(image, psm=psm)

            with image.rotate(180) as flipped_image:
                flipped_data = invoke_ocr(flipped_image, psm=psm)

            flipped = (
                _ocr_quality(flipped_data)
                > _ocr_quality(data) + 5
            )

            if flipped:
                data = flipped_data

            def group(refine_lines=None):
                return _group_lines(
                    data, region, image.size, flipped, scale, page=page,
                    structured=structured, refine_lines=refine_lines, link_schedule=adaptive,
                )

            if adaptive:
                available = remaining_seconds(deadline, return_margin_sec=return_margin_sec)
                budget = TILED_REGION_OCR_SECONDS if available is None else min(
                    TILED_REGION_OCR_SECONDS, available - 1,
                )
                if budget > 0:
                    def refine(lines, raster):
                        refined, _ = refine_large_image(
                            raster, lines, ocr_image_data, perf_counter() + budget,
                            max_pixels=MAX_TILED_OCR_PIXELS,
                            max_passes=TILED_REGION_OCR_PASSES, uncertain_only=True,
                        )
                        return refined

                    if flipped:
                        with image.rotate(180) as raster:
                            return group(lambda lines: refine(lines, raster))
                    return group(lambda lines: refine(lines, image))
            return group()
        except OCRError as exc:
            raise OCRError(
                f"{page.number + 1}페이지: {exc}",
                reason=exc.reason,
            ) from exc
        finally:
            image.close()
            page_state["ocr_duration_seconds"] += max(0.0, perf_counter() - ocr_started)

    try:
        with pymupdf.open(path) as document:
            if document.needs_pass:
                raise ParserError(
                    "비밀번호로 보호된 PDF는 분석할 수 없습니다.",
                    reason="PASSWORD_PROTECTED",
                )

            for page_number, page in enumerate(
                document, start=1
            ):
                remaining_seconds(
                    deadline,
                    return_margin_sec=return_margin_sec,
                )
                blocks = []
                page_state = {
                    "ocr_attempted": False,
                    "ocr_duration_seconds": 0.0,
                }
                warnings = []

                for block in page.get_text("blocks"):
                    (
                        x0, y0, x1, y1,
                        text, _block_no, block_type
                    ) = block

                    if (
                        block_type != 0
                        or not isinstance(text, str)
                        or not text.strip()
                    ):
                        continue

                    blocks.append({
                        "text": text.strip(),
                        "bbox": [x0, y0, x1, y1],
                        "source": "native",
                    })

                native_blocks = list(blocks)
                has_native_text = bool(
                    native_blocks
                )

                image_regions = []
                seen_regions = set()

                for image_info in page.get_image_info():
                    region = _to_page_space(
                        page,
                        image_info["bbox"],
                    )

                    if (
                        region.is_empty
                        or region.get_area()
                        < MIN_IMAGE_AREA
                    ):
                        continue

                    region_key = tuple(
                        round(value, 2)
                        for value in region
                    )

                    if region_key in seen_regions:
                        continue

                    seen_regions.add(region_key)
                    image_regions.append(region)

                image_dominant = _is_image_dominant(
                    page,
                    image_regions,
                    native_blocks,
                )

                tiled_scan = not has_native_text and not image_dominant and _is_tiled_scan(page.rect, image_regions)
                whole_scan = not has_native_text and (image_dominant or not image_regions or tiled_scan)
                if whole_scan:
                    scale = _tiled_ocr_scale(page.rect) if tiled_scan else OCR_SCALE
                    blocks.extend(run_ocr(
                        page, page.rect, page_state, scale=scale, structured=True, adaptive=tiled_scan,
                    ))

                elif image_dominant:
                    # 표지처럼 이미지가 중심인 페이지:
                    # 전체 페이지를 PSM 11로 분석한다.
                    try:
                        ocr_blocks = run_ocr(
                            page,
                            page.rect,
                            page_state,
                            psm=11,
                            scale=COVER_OCR_SCALE,
                        )
                    except OCRError:
                        if has_native_text:
                            warnings.append({
                                "type": "PARTIAL_OCR_FAILURE",
                                "message": (
                                    "전체 페이지 OCR에 실패해 "
                                    "기존 텍스트만 보존했습니다."
                                ),
                            })
                            ocr_blocks = []
                        else:
                            raise

                    warnings.extend(
                        _detect_numeric_conflicts(
                            native_blocks,
                            ocr_blocks,
                        )
                    )

                    for ocr_block in ocr_blocks:
                        if not _is_duplicate(
                            ocr_block, blocks
                        ):
                            blocks.append(ocr_block)

                elif image_regions:
                    for region in image_regions:
                        try:
                            ocr_blocks = run_ocr(
                                page,
                                region,
                                page_state,
                            )
                        except OCRError:
                            if has_native_text:
                                warnings.append({
                                    "type": "PARTIAL_OCR_FAILURE",
                                    "message": (
                                        "이미지 OCR에 실패해 "
                                        "일부 텍스트가 누락될 수 있습니다."
                                    ),
                                })
                                continue
                            raise

                        for ocr_block in ocr_blocks:
                            if not _is_duplicate(
                                ocr_block, blocks
                            ):
                                blocks.append(ocr_block)

                if not whole_scan:
                    blocks.sort(
                        key=lambda block: (
                            block["bbox"][1],
                            block["bbox"][0],
                        )
                    )

                page_result = {
                    "page": page_number,
                    "display_orientation_verified": page.rotation == 0,
                    "coordinate_system": {
                        "width": page.cropbox.width,
                        "height": page.cropbox.height,
                        "unit": "point",
                        "space": "unrotated_page",
                    },
                    "text": "\n".join(
                        block["text"]
                        for block in blocks
                    ),
                    "blocks": blocks,
                    "ocr_attempted": (
                        page_state["ocr_attempted"]
                    ),
                    "ocr_duration_ms": (
                        max(1, int(page_state["ocr_duration_seconds"] * 1000 + 0.999999))
                        if page_state["ocr_attempted"]
                        else 0
                    ),
                }

                if whole_scan or image_dominant:
                    page_result["ocr_psm"] = 3 if whole_scan else 11

                if warnings:
                    page_result["ocr_warnings"] = warnings

                results.append(page_result)

    except pymupdf.FileDataError as exc:
        raise ParserError(
            "PDF 파일이 손상되었거나 읽을 수 없습니다.",
            reason="CORRUPTED_FILE",
        ) from exc

    except (FileNotFoundError, ParserError):
        raise

    except Exception as exc:
        raise ParserError(
            "PDF 텍스트 추출 중 오류가 발생했습니다.",
            reason="PDF_EXTRACTION_FAILED",
        ) from exc

    return results
