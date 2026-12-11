"""원문 인용 비교용 문자열 도구."""

from dataclasses import dataclass
import unicodedata

from preprocessing.text_cleaning import nfc_edits


@dataclass(frozen=True)
class EvidenceMatch:
    paragraph_index: int | None
    quote: str | None
    candidate_count: int
    normalization_applied: bool


def text_ranges(text: str, value: str):
    """Yield all exact ranges, including overlapping occurrences."""
    if not value:
        return
    start = text.find(value)
    while start != -1:
        yield start, start + len(value)
        start = text.find(value, start + 1)


def _nfc_without_whitespace(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFC", text) if not char.isspace())


def _canonical_ranges(text: str, target: str):
    if target not in _nfc_without_whitespace(text):
        return
    # Reuse the same NFC edit boundaries as the preprocessing source map.
    characters = []
    cursor = 0
    edits = () if unicodedata.is_normalized("NFC", text) else nfc_edits(text)
    for start, end, replacement in edits:
        characters.extend((text[i], i, i + 1) for i in range(cursor, start))
        characters.extend((char, start, end) for char in replacement)
        cursor = end
    characters.extend((text[i], i, i + 1) for i in range(cursor, len(text)))
    kept = [(char, start, end) for char, start, end in characters if not char.isspace()]
    flattened = "".join(char for char, _, _ in kept)
    for start, end in text_ranges(flattened, target):
        raw_start, raw_end = kept[start][1], kept[end - 1][2]
        # A hit must represent the entire original span, never a fraction of an NFC edit.
        if _nfc_without_whitespace(text[raw_start:raw_end]) == target:
            yield raw_start, raw_end


def resolve_evidence_quote(paragraphs: list[dict], index: int, quote: object) -> EvidenceMatch:
    """Resolve an exact declared location or a unique canonical match in the input."""
    if not isinstance(quote, str) or not quote.strip():
        return EvidenceMatch(None, None, 0, False)

    if 0 <= index < len(paragraphs):
        exact = list(text_ranges(paragraphs[index]["text"], quote))
        if exact:
            return EvidenceMatch(
                index if len(exact) == 1 else None,
                quote if len(exact) == 1 else None,
                len(exact),
                False,
            )

    target = _nfc_without_whitespace(quote)
    candidates = [
        (i, start, end)
        for i, paragraph in enumerate(paragraphs)
        for start, end in _canonical_ranges(paragraph["text"], target)
    ]
    if len(candidates) != 1:
        return EvidenceMatch(None, None, len(candidates), True)
    index, start, end = candidates[0]
    return EvidenceMatch(index, paragraphs[index]["text"][start:end], 1, True)


def locate_text(haystack: str, needle: str) -> str | None:
    """haystack 안에서 needle을 찾아 원문 그대로의 부분 문자열을 반환한다.

    공백(줄바꿈·전각 공백 포함) 차이는 무시하지만, 문자 순서는
    연속되어야 한다. 찾지 못하면 None을 반환한다.
    """
    if not isinstance(haystack, str) or not isinstance(needle, str):
        return None

    if not needle.strip():
        return None

    if needle in haystack:
        return needle

    kept = [
        (index, char)
        for index, char in enumerate(haystack)
        if not char.isspace()
    ]
    target = "".join(char for char in needle if not char.isspace())
    flat = "".join(char for _, char in kept)

    position = flat.find(target)

    if position < 0:
        return None

    start = kept[position][0]
    end = kept[position + len(target) - 1][0] + 1

    return haystack[start:end]


def contains_text(haystack: str, needle: str) -> bool:
    return locate_text(haystack, needle) is not None
