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
SCALE_QUALIFIER = re.compile(r"\d+(?:\.\d+)?\s*만\s*점")
NOISY_TAIL = re.compile(r"(?:하며|하고|이며|또는|및)\s+((?!(?:kg|cm|mm|ml)\b)[a-z]{2,3})\s*(?:$|\n)")
TITLE_CUE = re.compile(r"공\s*고|모\s*집|선\s*발|채\s*용|안\s*내")
TITLE_NOISE = re.compile(r"^\s*[!|?\[\]{}]+")
QUALIFIER_START = re.compile(r"^\s*[(（{\[]")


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
    for index, line in enumerate(lines):
        if (line.bbox[1] < .25 * image.height and line.height >= .04 * image.height
                and TITLE_CUE.search(line.text) and TITLE_NOISE.search(line.text)):
            x0, y0, x1, y1 = line.bbox
            h = line.height
            earlier = [other.bbox[3] for other in lines if other.bbox[1] < y0
                       and other.text.strip().isdigit() and other.bbox[3] < y0 + h // 3]
            top = max([y0] + [bottom + h // 20 for bottom in earlier])
            regions.append(Region(index, "title", _clip((x0 - h // 2, top, x1 + h // 8, y1), image)))
            break
    for index, line in enumerate(lines):
        if not NOISY_TAIL.search(line.text) or NUMBERS.search(line.text):
            continue
        x0, y0, x1, y1 = line.bbox
        h = line.height
        neighbors = [other for other in lines if y0 < other.bbox[1] < y1
                     and abs(other.bbox[0] - x0) <= h // 2]
        if neighbors:
            right = max(other.bbox[2] for other in neighbors)
            bottom = max(other.bbox[3] for other in neighbors)
            regions.append(Region(index, "prose", _clip((x0 - h // 3, y0 - h // 20,
                                                        max(x1, right) + h // 4, bottom + h // 20), image)))
            break
    return [region for region in regions if
            0 < (region.box[2] - region.box[0]) * (region.box[3] - region.box[1])
            <= .15 * image.width * image.height]


def read_region(image, region, ocr, timeout):
    started = perf_counter()
    x, y, _, _ = region.box
    # Expand small print only. The twofold scale is inverted before locations
    # enter the parser, so the public coordinate system remains original_image.
    with ImageOps.grayscale(image.crop(region.box)) as gray:
        scale = 2 if region.kind == "title" or (region.kind == "condition" and image.width <= 1000) else 1
        if region.kind in {"label", "header"} or (region.kind == "condition" and scale == 1):
            gray = gray.point(lambda value: 0 if value < 110 else 255)
        elif scale == 2:
            gray = ImageOps.autocontrast(gray).resize((gray.width * 2, gray.height * 2), Image.Resampling.BICUBIC)
        border = 10 if region.kind != "condition" else 0
        with ImageOps.expand(gray, border=border, fill=255) as raster:
            remaining = timeout - (perf_counter() - started)
            if remaining <= 0:
                raise ParserTimeoutError("영역 OCR 제한 시간이 초과되었습니다.")
            psm = {"condition": 11, "prose": 6}.get(region.kind, 7)
            raw = ocr(raster, psm=psm, timeout_sec=remaining)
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
    if kind == "prose":
        noise = NOISY_TAIL.search(original.text)
        anchor = "".join(original.text[:noise.start(1)].split()) if noise else ""
        supported = [
            line for line in matching
            if anchor and anchor in "".join(line.text.split())
            and not NOISY_TAIL.search(line.text) and not NUMBERS.search(line.text)
            and line.confidence >= original.confidence
        ]
        return (replace(supported[0], group=original.group), None) if len(supported) == 1 else (original, None)
    if kind == "condition":
        new = max(matching, key=lambda line: (
            bool(COMPARISON.search("".join(line.text.split())) and NUMBERS.search(line.text)), line.confidence,
        ))
    else:
        new = max(matching, key=lambda line: line.confidence)
    before, after = ("".join(line.text.split()) for line in (original, new))
    if kind == "title":
        anchor = TITLE_NOISE.sub("", before)
        if (TITLE_CUE.search(after) and not TITLE_NOISE.search(after)
                and anchor in after and NUMBERS.findall(before) == NUMBERS.findall(after)):
            return replace(new, group=original.group), None
        return original, None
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


def condition_continuation(main, alternatives, existing=()):
    """Keep a locally aligned, parenthesized score-scale qualifier with its threshold."""
    if not (CONDITION.search("".join(main.text.split())) and COMPARISON.search(main.text)):
        return None
    if SCALE_QUALIFIER.search(main.text):
        return None
    left, top, right, bottom = main.bbox
    candidates = []
    for line in alternatives:
        x0, y0, x1, y1 = line.bbox
        if (line.confidence >= 78 and top < y0 and bottom - main.height / 3 <= y0 <= bottom + main.height
                and y1 > bottom and abs(x0 - left) <= 2 * main.height and x1 <= right + main.height
                and _intersection(main, line)[0] >= .7 * (x1 - x0)
                and QUALIFIER_START.match(line.text) and SCALE_QUALIFIER.search(line.text)
                and re.search(r"[)）}]", line.text) and not COMPARISON.search(line.text)):
            candidates.append(line)
    if len(candidates) != 1:
        return None
    line = candidates[0]
    if any(SCALE_QUALIFIER.search(other.text) and all(_intersection(line, other))
           for other in existing):
        return None
    box = (min(left, line.bbox[0]), top, max(right, line.bbox[2]), line.bbox[3])
    return replace(main, text=f"{main.text}\n{line.text}", bbox=box,
                   confidence=min(main.confidence, line.confidence), words=())
