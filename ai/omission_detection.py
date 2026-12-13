"""Conservative diagnostics for missing core fields with contextual source evidence."""

import re

from ai.text_utils import contains_text, resolve_evidence_quote
from ai.schedule_context import OUTLINE_PREFIX, notice_scopes, recruitment_round

DEADLINE = re.compile(r"(?:모집|접수|신청|제출)(?:마감(?:일)?|기한)")
OTHER_EVENT = re.compile(r"발표|심사|선정|문의|지급|교육")
ELIGIBILITY = re.compile(r"(?:지원|신청|응모)(?:자격|대상)")
STUDENT_CONDITION = re.compile(r"대학.{0,24}\d+학년.{0,18}재학")
RESTRICTION = re.compile(
    r"(?:지원|신청|응모|참여|수혜|선발|채용)(?:\s*(?:대상|자격|이력|횟수))?\s*"
    r"(?:이|가|은|는|을|를)?\s*(?:불가|제한(?:됨|된다)?|금지|제외(?:됨|된다)?)\s*[.)。]?$"
)
EXCEPTION = re.compile(r"^\s*(?:\(\s*)?(?:(?:단|다만)(?=\s|[,，:])\s*[,，:]?|예외\s*[:：])\s*(?=\S)")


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


def flag_uncovered_eligibility_restrictions(fields: dict, paragraphs: list[dict]) -> list[dict]:
    """Surface an explicit restriction or exception for review without inferring a value."""
    items = fields.get("eligibility_conditions")
    if (not isinstance(items, list) or any(not isinstance(item, dict) for item in items)
            or not isinstance(paragraphs, list) or any(
                not isinstance(p, dict) or not isinstance(p.get("text"), str)
                or not isinstance(p.get("source_location"), dict) for p in paragraphs
            )):
        return []
    note = "신청 또는 참여 제한과 원문에 안내된 예외가 적용되는지 확인해야 합니다."
    scopes = notice_scopes(paragraphs, include_generic=True)
    extracted_items = list(items)
    emitted: dict[tuple, int] = {}
    repeated_sources = []

    def flag(item: dict) -> None:
        reasons = item.setdefault("review_reasons", [])
        if isinstance(reasons, list) and "exception_complex" not in reasons:
            reasons.append("exception_complex")
            existing_note = item.get("review_note")
            item["review_note"] = f"{existing_note} {note}" if isinstance(existing_note, str) and existing_note else note

    def add_review(index: int, quote: str) -> None:
        items.append({
            "item_status": "insufficient_evidence", "paragraph_index": index,
            "source_value": quote, "evidence_quote": quote, "normalized_value": None,
            "review_reasons": ["evidence_insufficient", "exception_complex"], "review_note": note,
        })

    model_indices = {item.get("paragraph_index") for item in extracted_items
                     if type(item.get("paragraph_index")) is int}
    for index in sorted(range(len(paragraphs)), key=lambda i: i not in model_indices):
        paragraph = paragraphs[index]
        if paragraph["source_location"].get("locator_type") in {"image_region", "pdf_ocr"}:
            continue
        text = paragraph["text"].strip()
        restriction = text
        inline = re.search(r"\(\s*(?=단\s*[,，:]|다만(?:\s|[,，:])|예외\s*[:：])", text)
        if inline:
            restriction = text[:inline.start()].rstrip()
        if not RESTRICTION.search(restriction) or len(restriction) > 240:
            continue
        exception_index = index
        exception = text[inline.start():] if inline else None
        if not exception and index + 1 < len(paragraphs):
            following = paragraphs[index + 1]
            location, next_location = paragraph["source_location"], following["source_location"]
            if location.get("locator_type") != "image_region" and any(
                location.get(key) is not None for key in ("page", "section")
            ) and all(location.get(key) == next_location.get(key) for key in (
                "locator_type", "page", "section", "table_index", "cell",
            )) and EXCEPTION.match(following["text"]):
                exception_index, exception = index + 1, following["text"].strip()

        covered = [
            item for item in extracted_items
            if item.get("paragraph_index") == index and isinstance(item.get("evidence_quote"), str)
            and (contains_text(item["evidence_quote"], restriction)
                 or (contains_text(restriction, item["evidence_quote"])
                     and RESTRICTION.search(item["evidence_quote"])))
        ]
        location = paragraph["source_location"]
        exception_location = paragraphs[exception_index]["source_location"]
        identity_fields = ("locator_type", "page", "section", "paragraph_index", "table_index", "cell")
        key = (
            scopes[index], recruitment_round(paragraphs, index),
            _compact(OUTLINE_PREFIX.sub("", restriction)), _compact(exception or ""),
            tuple(location.get(name) for name in identity_fields),
            tuple(exception_location.get(name) for name in identity_fields),
        )
        if not covered:
            if key in emitted and (scopes[index] is not None or abs(index - emitted[key]) == 1):
                repeated_sources.append({
                    "retained_input_index": emitted[key], "input_index": index,
                    "evidence_quote": text, "source_location": location,
                    **({"exception_input_index": exception_index,
                        "exception_quote": exception, "exception_source_location": exception_location}
                       if exception else {}),
                })
                continue
            add_review(index, text)
        emitted[key] = index
        if not exception:
            continue
        independently_covered = any(
            contains_text(item.get("evidence_quote"), exception)
            and (item.get("paragraph_index") == exception_index)
            for item in items if item not in covered
        )
        missing_exception = False
        exception_clause = EXCEPTION.sub("", exception).strip().removesuffix(")").rstrip(".。")
        for item in covered:
            value = item.get("normalized_value")
            exceptions = value.get("exceptions", []) if isinstance(value, dict) else []
            if isinstance(exceptions, list) and any(
                isinstance(part, str) and part.strip() and (
                    contains_text(part, exception_clause) and contains_text(exception, part)
                )
                for part in exceptions
            ) and contains_text(item["evidence_quote"], exception):
                continue
            missing_exception = True
            flag(item)
            original = resolve_evidence_quote(paragraphs, index, item["evidence_quote"])
            if (exception_index == index and original.paragraph_index == index
                    and resolve_evidence_quote(paragraphs, index, text).quote):
                item["evidence_quote"] = text
        if exception_index != index and not independently_covered and (missing_exception or not covered):
            add_review(exception_index, exception)
    return repeated_sources
