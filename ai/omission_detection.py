"""Conservative diagnostics for missing core fields with contextual source evidence."""

import re

DEADLINE = re.compile(r"(?:모집|접수|신청|제출)(?:마감(?:일)?|기한)")
OTHER_EVENT = re.compile(r"발표|심사|선정|문의|지급|교육")
ELIGIBILITY = re.compile(r"(?:지원|신청|응모)(?:자격|대상)")
STUDENT_CONDITION = re.compile(r"대학.{0,24}\d+학년.{0,18}재학")


def _compact(text: str) -> str:
    return "".join(text.split())


def _region(paragraph: dict) -> dict:
    return paragraph.get("source_location", {}).get("image_region") or {}


def _context_before(paragraphs: list[dict], index: int, pattern: re.Pattern, *, horizontal=False) -> bool:
    target = paragraphs[index]
    if pattern.search(_compact(target["text"])):
        return True
    box = _region(target)
    if not box:
        return False
    # Image headings and their values may be separate OCR lines. Require the
    # same visual row, or a nearby heading above the same column.
    for heading in paragraphs[max(0, index - 8):index + 9]:
        label = _compact(heading["text"]).strip("*·•:：")
        if not pattern.fullmatch(label):
            continue
        region = _region(heading)
        if not region:
            continue
        if horizontal:
            x_gap = box["x"] - region["x"] - region["width"]
            overlap = min(box["y"] + box["height"], region["y"] + region["height"]) - max(box["y"], region["y"])
            if 0 <= x_gap <= 2 * region["width"] and overlap >= .5 * min(box["height"], region["height"]):
                return True
        elif (0 <= box["y"] - region["y"] - region["height"] <= 4 * region["height"]
              and (region["x"] < box["x"] + box["width"]
                   and box["x"] < region["x"] + region["width"])):
            return True
    return False


def is_not_found(fields: dict, field: str) -> bool:
    items = fields.get(field, ())
    return len(items) == 1 and items[0].get("item_status") == "not_found"


def _deadline_index(document_input: dict, paragraphs: list[dict]) -> int | None:
    for candidate in document_input.get("date_candidates", []):
        index = candidate.get("input_index")
        value = candidate.get("normalized_value") or {}
        if (type(index) is int and 0 <= index < len(paragraphs)
                and value.get("date_type") in {"exact_date", "exact_datetime", "date_range", "open_ended"}
                and value.get("end_iso") and not candidate.get("review_required")
                and not OTHER_EVENT.search(_compact(paragraphs[index]["text"]))
                and _context_before(paragraphs, index, DEADLINE, horizontal=True)):
            return index
    return None


def _eligibility_index(paragraphs: list[dict]) -> int | None:
    for index, paragraph in enumerate(paragraphs):
        if (STUDENT_CONDITION.search(_compact(paragraph["text"]))
                and _context_before(paragraphs, index, ELIGIBILITY)):
            return index
    return None


def missing_field_signals(fields: dict, document_input: dict) -> dict[str, int]:
    """Return contextual evidence positions for missing fields without changing items."""
    paragraphs = document_input.get("paragraphs", [])
    signals = {}
    if is_not_found(fields, "final_deadlines"):
        index = _deadline_index(document_input, paragraphs)
        if index is not None:
            signals["final_deadlines"] = index
    if is_not_found(fields, "eligibility_conditions"):
        index = _eligibility_index(paragraphs)
        if index is not None:
            signals["eligibility_conditions"] = index
    return signals
