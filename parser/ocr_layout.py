"""Image OCR reading order and optional contrast-pass reconciliation."""

from collections import defaultdict
from dataclasses import dataclass
from statistics import median
import re


CONDITION_KIND = re.compile(r"소득분위|지원구간|평균평점|평점|학점|백분위")
COMPLETED_CONDITION = re.compile(r"\d+(?:\.\d+)?(?:점|분위|구간)?(?:이상|이하|이내|미만|초과)")


@dataclass(frozen=True)
class Line:
    text: str
    bbox: tuple[int, int, int, int]
    confidence: float
    group: tuple[int, int]
    words: tuple = ()

    @property
    def height(self):
        return self.bbox[3] - self.bbox[1]


def image_lines(data: dict, width: int, height: int, *, preserve_word_order=False,
                split_columns=True) -> tuple[list[Line], list[int]]:
    rows = defaultdict(list)
    for i, value in enumerate(data["text"]):
        text = value.strip()
        x, y = data["left"][i], data["top"][i]
        right, bottom = x + data["width"][i], y + data["height"][i]
        if not text or not (0 <= x < right <= width and 0 <= y < bottom <= height):
            continue
        group = data.get("block_num")
        key = (group[i], data["par_num"][i], data["line_num"][i]) if group else (i, 0, 0)
        rows[key].append(Line(text, (x, y, right, bottom), float(data["conf"][i]), key[:2]))

    lines, cuts = [], []
    for words in rows.values():
        if not preserve_word_order:
            words.sort(key=lambda word: word.bbox[0])
        split_gap = max(width * .035, median(word.height for word in words) * 1.8)
        chunks = [[]]
        for word in words:
            if chunks[-1]:
                previous = chunks[-1][-1]
                gap = word.bbox[0] - previous.bbox[2]
                mixed_sizes = (
                    max(word.height, previous.height) >= 1.8 * min(word.height, previous.height)
                    and previous.confidence < 75
                    and re.match(r"\d+[./]", word.text)
                )
                if split_columns and (gap > split_gap or (mixed_sizes and gap > .85 * min(word.height, previous.height))):
                    cuts.append((word.bbox[0] + previous.bbox[2]) // 2)
                    chunks.append([])
            chunks[-1].append(word)
        for chunk in chunks:
            boxes = [word.bbox for word in chunk]
            lengths = [len(word.text) for word in chunk]
            lines.append(Line(
                " ".join(word.text for word in chunk),
                (min(b[0] for b in boxes), min(b[1] for b in boxes),
                 max(b[2] for b in boxes), max(b[3] for b in boxes)),
                sum(word.confidence * n for word, n in zip(chunk, lengths)) / sum(lengths),
                chunk[0].group, tuple(chunk),
            ))
    return lines, cuts


def _intersection(a: Line, b: Line) -> tuple[int, int]:
    return (
        max(0, min(a.bbox[2], b.bbox[2]) - max(a.bbox[0], b.bbox[0])),
        max(0, min(a.bbox[3], b.bbox[3]) - max(a.bbox[1], b.bbox[1])),
    )


def reconcile_lines(base: list[Line], alternate: list[Line], *, conflicts=None) -> list[Line]:
    """Keep original lines unless spatially matching text has clearer coverage."""
    replacements = defaultdict(list)
    additions = []
    for line in alternate:
        if line.confidence < 78 or sum(c.isalnum() for c in line.text) < 3:
            continue
        matches = []
        for index, previous in enumerate(base):
            x, y = _intersection(line, previous)
            if (x >= .45 * min(line.bbox[2] - line.bbox[0], previous.bbox[2] - previous.bbox[0])
                    and y >= .45 * min(line.height, previous.height)):
                matches.append(index)
        if len(matches) == 1:
            replacements[matches[0]].append(line)
        elif not matches:
            additions.append(line)

    result = []
    for index, line in enumerate(base):
        alternatives = replacements[index]
        width = line.bbox[2] - line.bbox[0]
        coverage = sum(_intersection(line, option)[0] for option in alternatives)
        if (alternatives and coverage >= .50 * width
                and sum(len(option.text) for option in alternatives) >= .6 * len(line.text)
                and min(option.confidence for option in alternatives) >= line.confidence + 7):
            numbers = re.findall(r"\d+", line.text)
            replacement_numbers = re.findall(r"\d+", " ".join(option.text for option in alternatives))
            if numbers and replacement_numbers and numbers != replacement_numbers:
                result.append(line)
                if conflicts is not None and len(alternatives) == 1:
                    conflicts.append((line, alternatives[0]))
            else:
                result.extend(alternatives)
        else:
            result.append(line)
    return result + additions


def reading_order(lines: list[Line], cuts: list[int], width: int) -> list[Line]:
    """Separate columns within OCR groups, leaving aligned table rows in row order."""
    if not lines:
        return []
    line_height = median(line.height for line in lines)
    by_height = sorted(lines, key=lambda line: (line.bbox[1] + line.bbox[3]) / 2)
    rows = []
    for line in by_height:
        if not rows or sum(line.bbox[1::2]) - sum(rows[-1][0].bbox[1::2]) > .65 * line_height:
            rows.append([])
        rows[-1].append(line)
    ordered = [line for row in rows for line in sorted(row, key=lambda entry: entry.bbox[0])]
    if len(cuts) < 2:
        return ordered
    repeated = [cut for cut in cuts if sum(abs(other - cut) <= .08 * width for other in cuts) >= 2]
    if not repeated:
        return ordered
    x = min(repeated, key=lambda cut: (sum(line.bbox[0] < cut < line.bbox[2] for line in lines),
                                      abs(cut - width / 2)))

    result = []
    band = []

    def flush_band():
        left = [line for line in band if line.bbox[2] <= x]
        right = [line for line in band if line.bbox[0] >= x]
        # Regular, paired rows are more likely a table. A substantial unpaired
        # continuation is needed before changing their reading order.
        continues = any(
            len(line.text) >= 12 and not any(_intersection(line, other)[1] > .4 * min(line.height, other.height)
                                            for other in opposite)
            for side, opposite in ((left, right), (right, left)) for line in side
        )
        paired_labels = sum(
            len(line.text) <= 12 and any(_intersection(line, value)[1] > .4 * min(line.height, value.height)
                                         for value in right)
            for line in left
        )
        result.extend(left + right if len(left) >= 2 and len(right) >= 2
                      and len(left) + len(right) == len(band) and continues and paired_labels < 2 else band)

    gap_limit = line_height * 1.8
    for line in ordered:
        crossing = line.bbox[0] < x < line.bbox[2]
        if band and (crossing or line.bbox[1] - band[-1].bbox[3] > gap_limit):
            flush_band()
            band.clear()
        if crossing:
            result.append(line)
        else:
            band.append(line)
    flush_band()
    return result


def join_wrapped_lines(lines: list[Line]) -> list[Line]:
    """Keep close continuations in one region with their OCR line break intact."""
    blocks = []
    for previous, current in zip([None, *lines], lines):
        height = min(previous.height, current.height) if previous else 0
        horizontal_overlap = _intersection(previous, current)[0] if previous else 0
        old = "".join(previous.text.split()) if previous else ""
        new = "".join(current.text.split())
        old_kind, new_kind = CONDITION_KIND.search(old), CONDITION_KIND.search(new)
        separate_conditions = (
            old_kind and new_kind and old_kind.group() != new_kind.group()
            and COMPLETED_CONDITION.search(old) and COMPLETED_CONDITION.search(new)
        )
        if (previous and previous.group == current.group and len(previous.text) >= 18
                and not separate_conditions
                and abs(current.bbox[0] - previous.bbox[0]) <= height
                and horizontal_overlap >= .6 * min(previous.bbox[2] - previous.bbox[0],
                                                   current.bbox[2] - current.bbox[0])
                and .55 * height <= current.bbox[1] - previous.bbox[1] <= 1.45 * height
                and not re.match(r"\s*(?:[•*＊·ㆍ-]|\d+[.)]|[①-⑳]|(?:19|20)\d{2}[.년/-])",
                                 current.text)):
            first = blocks[-1]
            blocks[-1] = Line(
                first.text + "\n" + current.text,
                (min(first.bbox[0], current.bbox[0]), min(first.bbox[1], current.bbox[1]),
                 max(first.bbox[2], current.bbox[2]), max(first.bbox[3], current.bbox[3])),
                min(first.confidence, current.confidence), first.group,
            )
        else:
            blocks.append(current)
    return blocks
