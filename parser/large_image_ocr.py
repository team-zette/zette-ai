"""Select bounded, local OCR passes for high-resolution notices."""

import math
import re
from dataclasses import replace
from time import perf_counter

from PIL import Image, ImageOps

from parser.errors import OCRError, ParserTimeoutError
from parser.ocr_layout import _intersection, image_lines
from parser.ocr_regions import TITLE_CUE
from extraction.date_rules import extract_date_candidates


DOMAIN = re.compile(r"(?:https?://|www\.)[ \t]*[a-z0-9.-]+\.[a-z]{2,}(?![a-z])", re.I)
DURATION = re.compile(r"(?<!\d)[1-9]\d*시간")
DATE_ANCHOR = re.compile(r"(?:19|20)\d{2}[.년/-]")
URL_ANCHOR = re.compile(r"홈페이지|https?://|www\.", re.I)
ACTIVITY_ANCHOR = re.compile(r"시간.*(?:활동|봉사|교육|근무)")
OCR_BORDER = 14


def _compact(text):
    return "".join(text.split())


def _supported(text, kind):
    if kind == "date":
        return {
            (value["start_iso"], value["end_iso"])
            for candidate in extract_date_candidates(text, timezone_name="Asia/Seoul")
            if (value := candidate.normalized_value)
            and value["date_type"] == "date_range"
            and "T" in value["start_iso"] and "T" in value["end_iso"]
        }
    if kind == "url":
        return {_compact(match).lower() for match in DOMAIN.findall(text)}
    if kind == "activity":
        return set(DURATION.findall(_compact(text)))
    return {text} if TITLE_CUE.search(text) and len(re.findall(r"[가-힣]", text)) >= 5 else set()


def _regions(image, lines, *, uncertain_only=False):
    # Screen out flat regions on a bounded preview. Baselines and gutters
    # come from the first OCR pass, which already provides word geometry.
    ratio = min(1, 768 / max(image.size))
    size = tuple(max(1, round(length * ratio)) for length in image.size)
    with image.resize(size, Image.Resampling.BOX) as preview:
        scale_x, scale_y = image.width / preview.width, image.height / preview.height
        for kind, anchor in (("date", DATE_ANCHOR), ("url", URL_ANCHOR), ("activity", ACTIVITY_ANCHOR)):
            for index, line in enumerate(lines):
                if not anchor.search(_compact(line.text)) or _supported(line.text, kind):
                    continue
                if uncertain_only and line.confidence >= 75:
                    continue
                left, top, right, bottom = line.bbox
                height = line.height
                neighbors = sorted(
                    (other for other in lines
                     if _intersection(line, other)[1] >= .65 * height
                     and .55 * height <= other.height <= 1.6 * height),
                    key=lambda other: other.bbox[0],
                )
                for other in neighbors:
                    x0, _, x1, _ = other.bbox
                    if left - 1.5 * height <= x1 and x0 <= right + 1.5 * height:
                        left, right = min(left, x0), max(right, x1)
                # A broken OCR line can omit glyphs on either side of its box.
                # Only extend into blank space when no adjacent column is detected.
                padding = height // 3
                left_reach = (5 if kind == "url" else 1.5) * height if kind != "activity" else padding
                right_reach = 2 * height if kind == "date" else padding
                before = max((other.bbox[2] for other in neighbors
                              if other.bbox[2] < left - height
                              and other.bbox[2] - other.bbox[0] >= height), default=0)
                after = min((other.bbox[0] for other in neighbors
                             if other.bbox[0] > right + height
                             and other.bbox[2] - other.bbox[0] >= height), default=image.width)
                box = (
                    max(before, int((left - left_reach) / scale_x) * scale_x),
                    max(0, int((top - padding) / scale_y) * scale_y),
                    min(after, right + right_reach), min(image.height, bottom + padding),
                )
                with preview.crop((int(box[0] / scale_x), int(box[1] / scale_y),
                                   min(preview.width, int(box[2] / scale_x) + 1),
                                   min(preview.height, int(box[3] / scale_y) + 1))) as patch:
                    if any(hi - lo >= 45 for lo, hi in patch.getextrema()):
                        yield kind, index, tuple(map(int, box))
                break
        for index, line in enumerate(lines):
            if (line.bbox[1] < image.height * .25 and line.height > image.height * .035
                    and line.confidence < 65 and not _supported(line.text, "title")):
                left, top, right, bottom = line.bbox
                padding = line.height // 4
                yield "title", index, (
                    max(0, left - padding), max(0, top - padding),
                    min(image.width, right + padding), min(image.height, bottom + padding),
                )
                break


def _region_profile(crop, kind):
    if kind == "url":
        with crop.convert("HSV") as hsv, hsv.getchannel("S") as saturation, saturation.point(
            lambda value: 0 if value >= 115 else 255
        ) as mask:
            with ImageOps.invert(mask) as ink:
                colored = ink.getbbox()
            if colored and (
                .2 * crop.width <= colored[2] - colored[0] <= .65 * crop.width
                and .2 * crop.height <= colored[3] - colored[1] <= .85 * crop.height
            ):
                return mask.crop(colored), colored, True
    with ImageOps.grayscale(crop) as gray:
        return ImageOps.autocontrast(gray), (0, 0, crop.width, crop.height), False


def refine_large_image(image, lines, ocr, deadline, *, max_pixels, max_passes,
                       uncertain_only=False):
    attempts = 0
    recovered_links = []
    for kind, index, box in list(_regions(image, lines, uncertain_only=uncertain_only))[:max_passes]:
        if perf_counter() >= deadline:
            break
        left, top, right, bottom = box
        if not 0 < (right - left) * (bottom - top) <= max_pixels:
            continue
        with image.crop(box) as crop:
            source, content_box, color_url = _region_profile(crop, kind)
            with source as contrast:
                scale = min(1, 65 / contrast.height) if kind in {"date", "url"} else 1
                if color_url:
                    scale = min(1.5, 92 / contrast.height)
                size = tuple(max(1, round(length * scale)) for length in contrast.size)
                if (size[0] + 2 * OCR_BORDER) * (size[1] + 2 * OCR_BORDER) > max_pixels:
                    continue
                resampling = Image.Resampling.BICUBIC if color_url else Image.Resampling.LANCZOS
                with contrast.resize(size, resampling) as resized:
                    with (resized.point(lambda value: 0 if value < 160 else 255)
                          if kind == "title" else resized.copy()) as processed, ImageOps.expand(
                              processed, border=OCR_BORDER, fill=255
                          ) as raster:
                        remaining = deadline - perf_counter()
                        if remaining <= 0:
                            break
                        attempts += 1
                        try:
                            kwargs = {"lang": "eng"} if color_url else {}
                            raw = ocr(raster, psm=6 if kind == "title" else 7,
                                      timeout_sec=remaining, **kwargs)
                        except (OCRError, ParserTimeoutError):
                            continue
                        local, _ = image_lines(raw, *raster.size, split_columns=False)
        left, top, right, bottom = (left + content_box[0], top + content_box[1],
                                    left + content_box[2], top + content_box[3])
        for line in local:
            if line.confidence < 73 or not _supported(line.text, kind):
                continue
            x0, y0, x1, y1 = line.bbox
            scale_x, scale_y = size[0] / (right - left), size[1] / (bottom - top)
            mapped = (max(left, left + math.floor((x0 - OCR_BORDER) / scale_x)),
                      max(top, top + math.floor((y0 - OCR_BORDER) / scale_y)),
                      min(right, left + math.ceil((x1 - OCR_BORDER) / scale_x)),
                      min(bottom, top + math.ceil((y1 - OCR_BORDER) / scale_y)))
            if mapped[0] >= mapped[2] or mapped[1] >= mapped[3]:
                continue
            candidate = replace(lines[index], text=line.text, confidence=line.confidence,
                                bbox=mapped, words=())
            original = lines[index]
            if _intersection(candidate, original)[1] < .6 * min(candidate.height, original.height):
                continue
            if color_url:
                # This mask intentionally discards neutral glyphs. Keep the
                # surrounding text unchanged and retain the URL as its own block.
                if (_intersection(candidate, original)[0] >= .8 * (mapped[2] - mapped[0])
                        and DOMAIN.fullmatch(line.text.strip(" ()[]"))
                        and len(_supported(line.text, kind)) == 1):
                    recovered_links.append(candidate)
                    break
                continue
            covered = []
            for other_index, other in enumerate(lines):
                x, y = _intersection(candidate, other)
                if x >= .75 * (other.bbox[2] - other.bbox[0]) and y >= .55 * other.height:
                    covered.append(other_index)
            if index not in covered:
                continue
            proposed = _supported(candidate.text, kind)
            if any((verified := _supported(lines[i].text, kind))
                   and not verified <= proposed for i in covered):
                continue
            for other_index in covered:
                if other_index != index:
                    lines[other_index] = replace(lines[other_index], text="")
            lines[index] = candidate
            break
    return [line for line in lines if line.text] + recovered_links, attempts
