"""Bounded OCR retries for locally uncertain image text."""

import re
from dataclasses import replace
from itertools import groupby
from time import perf_counter
from typing import NamedTuple

from PIL import Image, ImageOps

from parser.errors import ParserTimeoutError
from parser.ocr_layout import Line, _intersection, image_lines


YEAR = re.compile(r"(?:19|20)\d{2}[.년/-]")
DATE = re.compile(r"((?:19|20)\d{2})[.년/-](\d{1,2})[.월/-](\d{1,2})")
BROKEN_DATE = re.compile(r"(?:\d{1,4}[./-]){2}\d{1,2}")
CONDITION = re.compile(r"평점|학점|분위|구간")
COMPARISON = re.compile(r"이상|이하|이내|초과|미만|[≥≤<>]=?")
NUMBERS = re.compile(r"\d+(?:\.\d+)?")


class Region(NamedTuple):
    index: int
    kind: str
    box: tuple[int, int, int, int]


def _clip(box, image):
    x0, y0, x1, y1 = box
    return max(0, x0), max(0, y0), min(image.width, x1), min(image.height, y1)


def _date_box(image, line):
    year = next((word for word in line.words if YEAR.match(word.text)), None)
    x0, y0, x1, y1 = line.bbox
    height = year.height if year else line.height
    x0 = year.bbox[0] if year else x0
    # Find the end of the large date glyphs. A smaller weekday annotation
    # can otherwise be read as extra digits. Never synthesize the weekday.
    with ImageOps.grayscale(image.crop((x0, y0, x1, y1))) as gray:
        pixels = gray.load()
        spans = []
        for x in range(gray.width):
            ys = [y for y in range(gray.height) if pixels[x, y] < 110]
            spans.append(ys[-1] - ys[0] + 1 if ys else 0)
    tall_end = 0
    offset = 0
    for ink, run in groupby(spans, key=bool):
        run = list(run)
        offset += len(run)
        if ink and max(run) >= .8 * height:
            tall_end = offset
    if tall_end >= 3 * height:
        x1 = min(x1, x0 + tall_end + height // 3)
    return _clip((x0 - height // 2, y0 - height // 5, x1, y1 + height // 5), image)


def _colored_header(image, line, column_left):
    """Find a broad saturated banner just above this column's text."""
    scale = max(1, image.width // 120)
    with image.resize((image.width // scale, image.height // scale), Image.Resampling.BOX) as small:
        pixels = small.load()
        left = max(0, (column_left - 2 * line.height) // scale)
        right = min(small.width, line.bbox[2] // scale)
        bottom = line.bbox[1] // scale
        top = max(0, bottom - 12 * line.height // scale)
        rows = []
        for y in range(top, bottom):
            ink = [x for x in range(left, right) if max(pixels[x, y]) - min(pixels[x, y]) >= 65]
            if ink:
                span = ink[-1] - ink[0] + 1
                if span * scale >= 3 * line.height and len(ink) >= .72 * span:
                    rows.append((ink[0], y, ink[-1] + 1))
    bands = []
    for row in rows:
        if (not bands or row[1] > bands[-1][-1][1] + 1
                or abs(row[0] - bands[-1][-1][0]) > 2):
            bands.append([])
        bands[-1].append(row)
    viable = [band for band in bands if .7 * line.height <= len(band) * scale <= 3 * line.height]
    if not viable:
        return None
    band = viable[-1]
    return _clip((min(row[0] for row in band) * scale + scale // 2,
                  band[0][1] * scale + scale // 2,
                  max(row[2] for row in band) * scale, (band[-1][1] + 1) * scale), image)


def select_regions(image, lines):
    dates, conditions = [], []
    for index, line in enumerate(lines):
        text = "".join(line.text.split())
        weak_number = any(word.confidence < 60 and NUMBERS.search(word.text) for word in line.words)
        date = DATE.search(text)
        if ((not date and BROKEN_DATE.search(text) and (weak_number or line.confidence < 70))
                or (date and (line.confidence < 70 or any(
                    word.confidence < 60 and re.search(r"\d.*[./-].*\d", word.text) for word in line.words
                )))):
            dates.append(index)
        elif ((CONDITION.search(text) and NUMBERS.search(text)
               and (line.confidence < 70 or not COMPARISON.search(text)))
              or (line.confidence < 75 and re.search(r"\d+\.\d+", text)
                  and re.search(r"[A-Za-z]{2}", text) and not COMPARISON.search(text))):
            conditions.append(index)

    regions = []
    for index in dates[:1]:
        date_line = lines[index]
        regions.append(Region(index, "date", _date_box(image, date_line)))
        for label_index, label in enumerate(lines):
            gap = date_line.bbox[0] - label.bbox[2]
            if (0 <= gap <= 2 * date_line.height and label.height >= 1.5 * date_line.height
                    and _intersection(label, date_line)[1] >= .6 * date_line.height
                    and label.confidence < 75 and not NUMBERS.search(label.text)):
                x0, y0, x1, y1 = label.bbox
                inset = label.height // 5
                regions.append(Region(label_index, "label", (x0 + inset, y0 + inset, x1 - inset, y1 - inset)))
                break
    for index in conditions[:1]:
        line = lines[index]
        x0, y0, x1, y1 = line.bbox
        h = line.height
        neighbors = [
            other for other in lines
            if 0 <= y0 - other.bbox[3] <= 3 * h and _intersection(line, other)[0] > h
        ]
        column_left = min((other.bbox[0] for other in neighbors), default=x0)
        padding = 3 * h // 4 if re.search(r"[A-Za-z]{2}", line.text) and re.search(r"\d+\.\d+", line.text) else 3 * h
        regions.append(Region(index, "condition", _clip((min(x0, column_left) - padding,
                                                       y0 - 7 * h // 6, x1 + h, y1 + 2 * h), image)))
        if re.search(r"\d+\.\d+", line.text):
            header = _colored_header(image, line, column_left)
            if header:
                regions.append(Region(-1, "header", header))
    return [region for region in regions if
            0 < (region.box[2] - region.box[0]) * (region.box[3] - region.box[1])
            <= .15 * image.width * image.height]


def read_region(image, region, ocr, timeout):
    started = perf_counter()
    x, y, _, _ = region.box
    # Expand small print only. The twofold scale is inverted before locations
    # enter the parser, so the public coordinate system remains original_image.
    with ImageOps.grayscale(image.crop(region.box)) as gray:
        scale = 2 if region.kind == "condition" and image.width <= 1000 else 1
        if region.kind in {"label", "header"} or (region.kind == "condition" and scale == 1):
            gray = gray.point(lambda value: 0 if value < 110 else 255)
        elif scale == 2:
            gray = ImageOps.autocontrast(gray).resize((gray.width * 2, gray.height * 2), Image.Resampling.BICUBIC)
        border = 10 if region.kind != "condition" else 0
        with ImageOps.expand(gray, border=border, fill=255) as raster:
            remaining = timeout - (perf_counter() - started)
            if remaining <= 0:
                raise ParserTimeoutError("영역 OCR 제한 시간이 초과되었습니다.")
            raw = ocr(raster, psm=11 if region.kind == "condition" else 7, timeout_sec=remaining)
            lines, _ = image_lines(raw, *raster.size)
    translated = []
    for line in lines:
        left, top, right, bottom = line.bbox
        box = _clip((x + (left - border) // scale, y + (top - border) // scale,
                     x + (right - border + scale - 1) // scale,
                     y + (bottom - border + scale - 1) // scale), image)
        if box[0] < box[2] and box[1] < box[3]:
            translated.append(replace(line, bbox=box, words=()))
    return translated


def choose_region_line(original, alternatives, kind):
    """Return the accepted OCR line, or flag a conflicting reading without replacing it."""
    matching = []
    for line in alternatives:
        x, y = _intersection(original, line)
        required_width = original.bbox[2] - original.bbox[0]
        if kind == "label":
            required_width = min(required_width, line.bbox[2] - line.bbox[0])
        overlap = .45 if kind == "condition" and re.search(r"[A-Za-z]{2}", original.text) else .55
        if (line.confidence >= 78 and y >= .55 * min(original.height, line.height)
                and x >= overlap * required_width):
            matching.append(line)
    if not matching:
        return original, None
    if kind == "condition":
        new = max(matching, key=lambda line: (
            bool(COMPARISON.search("".join(line.text.split())) and NUMBERS.search(line.text)), line.confidence,
        ))
    else:
        new = max(matching, key=lambda line: line.confidence)
    before, after = ("".join(line.text.split()) for line in (original, new))
    if kind == "label":
        return (replace(new, group=original.group), None) if (
            new.confidence >= original.confidence + 10 and re.fullmatch(r"[가-힣]{2,}", after)
        ) else (original, None)
    if kind == "date":
        old_date, new_date = DATE.search(before), DATE.search(after)
        if (not new_date or re.search(r"\d[:시]\d?", before)
                or len(DATE.findall(before)) > 1):
            return original, None
        # A different readable date must never win merely because the retry
        # has higher OCR confidence. Date readings conserve the numeric span.
        if old_date and old_date.groups() != new_date.groups():
            return original, new
        broken = BROKEN_DATE.search(before) if not old_date else None
        if broken and tuple(re.findall(r"\d+", broken.group())[-2:]) != new_date.groups()[1:]:
            return original, new
        if not old_date or re.match(r"^\.\d", before[old_date.end():]):
            return replace(new, group=original.group), None
        return original, None
    # List numbering is layout, not part of the comparison value.
    old_numbers, new_numbers = (NUMBERS.findall(re.sub(r"^\d+[.)](?!\d)", "", line.text))
                                for line in (original, new))
    if new_numbers and old_numbers and old_numbers != new_numbers:
        return original, new
    old_op, new_op = COMPARISON.search(before), COMPARISON.search(after)
    if old_op and new_op and old_op.group() != new_op.group():
        return original, new
    if new_numbers and (new_op and not old_op or new.confidence >= original.confidence + 10):
        return replace(new, group=original.group), None
    return original, None
