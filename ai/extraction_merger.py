"""규칙 날짜 후보와 Gemini 중간 결과를 review-first 정책으로 결합한다."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import re
from typing import Any

from ai.extraction_errors import EvidenceDiagnostic, ExtractionInputError, OutputValidationError
from ai.date_value_utils import iso_equal, range_end_value
from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.extraction_validator import validate_cross_field_consistency, validate_grounding
from ai.omission_detection import flag_uncovered_eligibility_restrictions
from ai.source_qualifiers import preserve_source_qualifiers
from ai.schedule_context import obligation_key, referenced_paragraphs
from ai.text_utils import contains_text, resolve_evidence_quote
from extraction.merge_policy import DateCandidatePolicy, MergeDecisionCode
from extraction.date_context import labeled_date
from extraction.date_rules import EXPRESSION


DATE_FIELDS = {"periods", "final_deadlines"}
DATE_FIELD_ORDER = ("periods", "final_deadlines")
APPLICATION_STEPS = re.compile(
    r"[①-⑳]\s*(?P<write>(?:온라인\s*)?신청서\s*작성)\s*및\s*"
    r"(?P<consent>신청인\s*동의)\s*,\s*"
    r"(?P<upload>필수\s*제출\s*서류\s*(?:\([^()]*\)\s*)?업로드)"
)
FINAL_SUBMISSION_STEP = re.compile(
    r"[①-⑳]\s*(?:[^()\n]{0,80}\[신청하기\]\s*버튼\s*클릭\s*\()?"
    r"(?P<submit>최종\s*제출)\)?"
)
ACTION_STEP_PATTERNS = {
    "write": re.compile(r"(?:신청서|지원서)\s*작성"),
    "consent": re.compile(r"(?:신청인\s*)?동의"),
    "upload": re.compile(r"서류.*(?:첨부|업로드)"),
    "submit": re.compile(r"최종\s*제출"),
}
DATE_VALUE_KEYS = (
    "start_iso",
    "end_iso",
    "precision",
    "timezone",
    "relative_to_event",
    "offset_value",
    "offset_unit",
    "boundary",
)
DATE_CONTEXT = re.compile(
    r"마감|기한|일정|기간|접수|신청|제출|발표|통보|"
    r"deadline|due|close|date|period|schedule|submit",
    re.IGNORECASE,
)
POSTMARK_CONDITION = re.compile(
    r"\s*[*※]?\s*((?:우편\s*접수\s*시\s*)?(?:접수\s*)?마감일\s*"
    r"(?:우편\s*)?소인\s*분?\s*까지(?:\s*유효)?)"
)
MONTH_NAMES = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
SOURCE_ZONE = re.compile(
    r"\b(?:UTC|GMT|KST|EST|EDT|PST|PDT|CST|CDT|MST|MDT)\b"
    r"|\b[A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)*\b",
    re.IGNORECASE,
)
KNOWN_ZONE_OFFSETS = {
    "asia/seoul": {"+09:00"},
    "kst": {"+09:00"},
    "est": {"-05:00"},
    "edt": {"-04:00"},
    "pst": {"-08:00"},
    "pdt": {"-07:00"},
    "cst": {"-06:00"},
    "cdt": {"-05:00"},
    "mst": {"-07:00"},
    "mdt": {"-06:00"},
    "europe/london": {"+00:00", "+01:00", "Z"},
    "utc": {"+00:00", "Z"},
    "gmt": {"+00:00", "Z"},
}
RELATIVE_UNITS = {
    "day": r"(?:일|days?)",
    "business_day": r"(?:영업일|business\s+days?)",
    "week": r"(?:주|weeks?)",
    "month": r"(?:개월|months?)",
}
RELATIVE_BOUNDARIES = {
    "within": r"(?:이내|within)",
    "before": r"(?:전|before)",
    "after": r"(?:후|after)",
}


@dataclass(frozen=True)
class HybridMergeResult:
    """사용자 결과와 응답 밖 내부 결합 추적을 분리한다."""

    result: dict[str, Any]
    merge_trace: dict[str, Any]
    source_trace: dict[str, int] | None = None


def _candidate_indices(candidate: dict[str, Any], paragraphs: list[dict]) -> tuple[int, ...]:
    location = candidate.get("source_location")
    if not isinstance(location, dict):
        return ()
    aliases = candidate.get("input_indices")
    if isinstance(aliases, list) and aliases and all(type(index) is int for index in aliases):
        selected = tuple(dict.fromkeys(aliases))
        verify_location = True
    else:
        index = candidate.get("input_index")
        verify_location = type(index) is int
        if not verify_location:
            index = location.get("paragraph_index")
        selected = (index,) if type(index) is int else ()
    return tuple(
        index
        for index in selected
        if 0 <= index < len(paragraphs)
        and isinstance(paragraphs[index], dict)
        and (
            not verify_location
            or paragraphs[index].get("source_location") == location
        )
    )


def _candidates_at(
    candidates: list[dict[str, Any]],
    paragraphs: list[dict],
    paragraph_index: int,
    evidence_quote: str,
) -> list[dict[str, Any]]:
    located = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        source_text = candidate.get("source_text")
        if (
            paragraph_index in _candidate_indices(candidate, paragraphs)
            and isinstance(source_text, str)
            and source_text
            and (
                contains_text(evidence_quote, source_text)
                or contains_text(source_text, evidence_quote)
            )
        ):
            located.append(candidate)
    return located


def _referenced_candidates(
    candidates: list[dict[str, Any]],
    paragraphs: list[dict],
    paragraph_index: int,
) -> list[dict[str, Any]]:
    referenced = set(referenced_paragraphs(paragraphs, paragraph_index))
    return [
        candidate
        for candidate in candidates
        if isinstance(candidate, dict)
        and referenced.intersection(_candidate_indices(candidate, paragraphs))
        and isinstance(candidate.get("source_text"), str)
        and any(
            contains_text(paragraphs[index].get("text", ""), candidate["source_text"])
            for index in referenced.intersection(_candidate_indices(candidate, paragraphs))
        )
    ]


def _target_candidates(
    candidates: list[dict[str, Any]],
    paragraphs: list[dict],
    paragraph_index: int,
    evidence_quote: str,
    field_name: str,
) -> list[dict[str, Any]]:
    located = _candidates_at(candidates, paragraphs, paragraph_index, evidence_quote)
    if field_name == "required_actions":
        for candidate in _referenced_candidates(candidates, paragraphs, paragraph_index):
            if candidate not in located:
                located.append(candidate)
    return located


def _resolved_input_index(
    paragraphs: list[dict],
    paragraph_index: Any,
    evidence_quote: Any,
) -> int | None:
    if type(paragraph_index) is not int or not 0 <= paragraph_index < len(paragraphs):
        return None
    if any(not isinstance(p, dict) or not isinstance(p.get("text"), str) for p in paragraphs):
        return None
    return resolve_evidence_quote(paragraphs, paragraph_index, evidence_quote).paragraph_index


def _date_values_compatible(
    gemini: Any,
    rule: Any,
    *,
    allow_deadline_boundary: bool = False,
) -> bool:
    if not isinstance(gemini, dict) or not isinstance(rule, dict):
        return False
    gemini_type = gemini.get("date_type")
    rule_type = rule.get("date_type")
    regular_type = (
        gemini_type == rule_type
        or (rule_type == "exact_date" and gemini_type == "time_unspecified")
    )
    deadline_boundary = (
        allow_deadline_boundary
        and rule_type == "open_ended"
        and rule.get("start_iso") is None
        and isinstance(rule.get("end_iso"), str)
        and gemini_type in {"exact_date", "exact_datetime", "time_unspecified"}
        and iso_equal(gemini.get("start_iso"), rule.get("end_iso"))
        and iso_equal(gemini.get("end_iso"), rule.get("end_iso"))
    )
    if not (regular_type or deadline_boundary):
        return False
    for key in DATE_VALUE_KEYS:
        if deadline_boundary and key in {"start_iso", "end_iso"}:
            continue
        gemini_value = gemini.get(key)
        rule_value = rule.get(key)
        if key in {"timezone", "relative_to_event", "offset_value", "offset_unit", "boundary"}:
            if gemini_value is not None and gemini_value != rule_value:
                return False
        elif key in {"start_iso", "end_iso"}:
            if not iso_equal(gemini_value, rule_value):
                return False
        elif gemini_value != rule_value:
            return False
    return True


def _add_review(raw: dict[str, Any], reasons: list[str], note: str) -> None:
    existing = raw.get("review_reasons", [])
    if not isinstance(existing, list):
        raise OutputValidationError(
            "review_reasons는 배열이어야 합니다.",
            reason="INVALID_STRUCTURE",
        )
    raw["review_reasons"] = list(dict.fromkeys(existing + reasons))
    current_note = raw.get("review_note")
    notes = [
        value
        for value in (current_note, note)
        if isinstance(value, str) and value.strip()
    ]
    raw["review_note"] = " ".join(dict.fromkeys(notes))


def _ambiguous_date() -> dict[str, Any]:
    return {
        "date_type": "ambiguous",
        "start_iso": None,
        "end_iso": None,
        "timezone": None,
        "precision": "unknown",
        "conflict_values": [],
        "notes": "규칙 후보와 Gemini 정규화가 일치하지 않아 값을 선택하지 않음.",
    }


def _iso_supported_by_quote(value: str, quote: str) -> bool:
    match = re.match(
        r"^(?P<year>[0-9]{4})-(?P<month>[0-9]{2})-(?P<day>[0-9]{2})"
        r"(?:T(?P<hour>[0-9]{2}):(?P<minute>[0-9]{2})(?::(?P<second>[0-9]{2}))?)?",
        value,
    )
    if match is None:
        return False
    year = int(match["year"])
    month = int(match["month"])
    day = int(match["day"])
    if not 1 <= month <= 12 or not 1 <= day <= 31:
        return False
    numeric = re.search(
        rf"(?<![0-9]){year}\s*(?:년\s*)?[-./ ]\s*0?{month}"
        rf"\s*(?:월\s*)?[-./ ]\s*0?{day}(?:일)?(?![0-9])",
        quote,
    )
    korean = re.search(
        rf"(?<![0-9]){year}년\s*0?{month}월\s*0?{day}일",
        quote,
    )
    english = re.search(
        rf"(?:{MONTH_NAMES[month - 1]}\s+0?{day}|0?{day}\s+{MONTH_NAMES[month - 1]})"
        rf"(?:st|nd|rd|th)?[,]?\s+{year}(?![0-9])",
        quote,
        re.IGNORECASE,
    )
    if not (numeric or korean or english):
        return False
    if match["hour"] is None:
        return True
    hour = int(match["hour"])
    minute = int(match["minute"])
    second = int(match["second"] or 0)
    seconds = f":{second:02d}" if second else r"(?::00)?"
    return bool(
        re.search(rf"(?<![0-9])0?{hour}:{minute:02d}{seconds}(?![0-9:])", quote)
        or (not second and re.search(rf"(?<![0-9])0?{hour}시\s*0?{minute}분", quote))
    )


def _timezone_supported_by_quote(value: dict[str, Any], quote: str) -> bool:
    timezone_name = value.get("timezone")
    source_zones = {match.group(0).lower() for match in SOURCE_ZONE.finditer(quote)}
    source_offsets = set(
        re.findall(r"(?:\bZ\b|(?<![0-9])[+-][0-9]{2}:[0-9]{2}(?![0-9]))", quote)
    )
    normalized_offsets = {
        match.group(1)
        for boundary in (value.get("start_iso"), value.get("end_iso"))
        if isinstance(boundary, str)
        for match in [re.search(r"(Z|[+-][0-9]{2}:[0-9]{2})$", boundary)]
        if match is not None
    }
    if timezone_name is None:
        if source_zones:
            return False
        return not normalized_offsets or normalized_offsets <= source_offsets
    if not isinstance(timezone_name, str) or not timezone_name:
        return False
    normalized_zone = timezone_name.lower()
    aliases = {normalized_zone}
    if normalized_zone == "asia/seoul":
        aliases.add("kst")
    timezone_is_offset = re.fullmatch(r"[+-][0-9]{2}:[0-9]{2}", timezone_name)
    timezone_is_utc_offset = re.fullmatch(
        r"(?:UTC|GMT)[+-][0-9]{2}:[0-9]{2}",
        timezone_name,
        re.IGNORECASE,
    )
    if timezone_is_offset:
        if timezone_name not in source_offsets:
            return False
    elif timezone_is_utc_offset:
        if timezone_name.lower() not in quote.lower():
            return False
    elif not (aliases & source_zones):
        return False
    allowed_offsets = KNOWN_ZONE_OFFSETS.get(normalized_zone)
    if normalized_offsets and allowed_offsets is not None:
        return normalized_offsets <= allowed_offsets
    if normalized_offsets and allowed_offsets is None:
        return normalized_offsets <= source_offsets
    return True


def _relative_base_evidence(value: dict[str, Any], quote: str) -> bool:
    event = value.get("relative_to_event")
    offset = value.get("offset_value")
    return (
        isinstance(event, str)
        and event.lower() in quote.lower()
        and type(offset) is int
        and re.search(rf"(?<![0-9]){offset}(?![0-9])", quote) is not None
    )


def _relative_unit_supported(unit: Any, quote: str) -> bool:
    if unit == "day" and re.search(r"영업일|business\s+days?", quote, re.IGNORECASE):
        return False
    pattern = RELATIVE_UNITS.get(unit)
    return pattern is not None and re.search(pattern, quote, re.IGNORECASE) is not None


def _base_date_evidence(value: dict[str, Any], quote: str) -> bool:
    date_type = value.get("date_type")
    if date_type in {
        "exact_date",
        "exact_datetime",
        "date_range",
        "open_ended",
        "time_unspecified",
    }:
        boundaries = list(
            dict.fromkeys(
                boundary
                for boundary in (value.get("start_iso"), value.get("end_iso"))
                if isinstance(boundary, str)
            )
        )
        return bool(boundaries) and all(
            _iso_supported_by_quote(boundary, quote) for boundary in boundaries
        )
    if date_type == "relative_deadline":
        return _relative_base_evidence(value, quote)
    return False


def _direct_date_evidence(value: dict[str, Any], quote: str) -> bool:
    date_type = value.get("date_type")
    if date_type in {"exact_date", "exact_datetime", "date_range", "open_ended", "time_unspecified"}:
        boundaries = list(
            dict.fromkeys(
                boundary
                for boundary in (value.get("start_iso"), value.get("end_iso"))
                if isinstance(boundary, str)
            )
        )
        return bool(boundaries) and all(
            _iso_supported_by_quote(boundary, quote) for boundary in boundaries
        ) and _timezone_supported_by_quote(value, quote)
    if date_type == "relative_deadline":
        boundary_pattern = RELATIVE_BOUNDARIES.get(value.get("boundary"))
        return (
            _relative_base_evidence(value, quote)
            and _relative_unit_supported(value.get("offset_unit"), quote)
            and boundary_pattern is not None
            and re.search(boundary_pattern, quote, re.IGNORECASE) is not None
        )
    if date_type == "ongoing":
        return "상시" in quote or "ongoing" in quote.lower()
    if date_type == "first_come_first_served":
        return "선착순" in quote or "first come" in quote.lower()
    if date_type == "ambiguous":
        return DATE_CONTEXT.search(quote) is not None
    return False


def _date_target(raw: dict[str, Any], field_name: str) -> dict[str, Any] | None:
    value = raw.get("normalized_value")
    if field_name == "required_actions":
        return value.get("due_date") if isinstance(value, dict) else None
    return value if field_name in DATE_FIELDS and isinstance(value, dict) else None


def _set_date_target(
    raw: dict[str, Any],
    field_name: str,
    value: dict[str, Any] | None,
) -> None:
    if field_name == "required_actions":
        normalized = raw.get("normalized_value")
        if isinstance(normalized, dict):
            normalized["due_date"] = value
    else:
        raw["normalized_value"] = value

def _is_valid_exact_datetime(value: dict[str, Any]) -> bool:
    """기존 날짜 스키마를 사용해 정확한 일시의 구조를 검증한다."""
    from jsonschema import Draft202012Validator, FormatChecker
    from ai.gemini_extractor import load_output_schema

    candidate = deepcopy(value)

    candidate.setdefault("conflict_values", [])
    candidate.setdefault("notes", None)

    schema = load_output_schema()

    validator = Draft202012Validator(
        {
            "$ref": "#/$defs/legacy_definitions/date_normalized",
            "$defs": schema["$defs"],
        },
        format_checker=FormatChecker(),
    )

    return validator.is_valid(candidate)

def _prepare_review_first(
    intermediate: dict[str, Any],
    document_input: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(intermediate, dict):
        raise OutputValidationError(
            "중간 결과는 JSON 객체여야 합니다.",
            reason="INVALID_STRUCTURE",
        )
    if not isinstance(document_input, dict):
        raise ExtractionInputError(
            "document_input은 객체여야 합니다.",
            reason="INVALID_DOCUMENT_INPUT",
        )
    prepared = deepcopy(intermediate)
    fields = prepared.get("fields")
    paragraphs = document_input.get("paragraphs")
    candidates = document_input.get("date_candidates", [])
    if not isinstance(fields, dict) or not isinstance(paragraphs, list):
        return prepared
    if not isinstance(candidates, list):
        raise ExtractionInputError(
            "date_candidates는 배열이어야 합니다.",
            reason="INVALID_DATE_CANDIDATES",
        )

    for field_name in (*DATE_FIELD_ORDER, "required_actions"):
        raw_items = fields.get(field_name)
        if not isinstance(raw_items, list):
            continue
        for raw in raw_items:
            if not isinstance(raw, dict) or raw.get("item_status") != "present":
                continue
            gemini_value = _date_target(raw, field_name)
            if not isinstance(gemini_value, dict) or gemini_value.get("date_type") == "conflict":
                continue
            paragraph_index = _resolved_input_index(
                paragraphs,
                raw.get("paragraph_index"),
                raw.get("evidence_quote"),
            )
            quote = raw.get("evidence_quote")
            if type(paragraph_index) is not int or not isinstance(quote, str):
                continue
            located = _target_candidates(
                candidates,
                paragraphs,
                paragraph_index,
                quote,
                field_name,
            )

            postmark = None
            if len(located) == 1 and field_name == "final_deadlines":
                source_text = located[0]["source_text"]
                paragraph = paragraphs[paragraph_index]["text"]
                if source_text in quote and paragraph.count(source_text) == 1:
                    suffix = paragraph.partition(source_text)[2]
                    if condition := POSTMARK_CONDITION.match(suffix):
                        postmark = condition[1]

            # A full range can support its end as a deadline only at this evidence location.
            rule_values = [candidate.get("normalized_value") for candidate in located]
            if len(located) == 1 and field_name in {"final_deadlines", "required_actions"}:
                original = rule_values[0]
                if isinstance(original, dict) and located[0]["source_text"] in quote:
                    endpoint = range_end_value(original)
                    if endpoint is not original:
                        if _date_values_compatible(gemini_value, original):
                            gemini_value = {**gemini_value, **endpoint}
                            _set_date_target(raw, field_name, gemini_value)
                        rule_values = [endpoint]
            matching = [
                candidate
                for candidate, comparison in zip(located, rule_values)
                if _date_values_compatible(
                    gemini_value,
                    comparison,
                    allow_deadline_boundary=field_name
                    in {"final_deadlines", "required_actions"},
                )
            ]
            if matching:
                if postmark:
                    gemini_value["notes"] = postmark
                def mixed_range(candidate):
                    value = candidate.get("normalized_value") or {}
                    edges = (value.get("start_iso"), value.get("end_iso"))
                    return (value.get("date_type") == "date_range"
                            and all(isinstance(edge, str) for edge in edges)
                            and ("T" in edges[0]) != ("T" in edges[1]))

                incomplete_range = any(mixed_range(candidate) for candidate in matching)
                candidate_reasons = list(
                    dict.fromkeys(
                        reason
                        for candidate in matching
                        for reason in candidate.get("review_reasons", [])
                        if isinstance(reason, str)
                        and not (field_name == "final_deadlines" and mixed_range(candidate)
                                 and reason == "date_incomplete"
                                 and gemini_value.get("date_type") == "exact_datetime")
                    )
                )
                if field_name == "periods" and incomplete_range:
                    for reason in ("date_incomplete", "normalization_uncertain"):
                        if reason not in candidate_reasons:
                            candidate_reasons.append(reason)
                candidate_notes = " ".join(
                    dict.fromkeys(
                        note
                        for candidate in matching
                        for note in (candidate.get("review_note"),)
                        if isinstance(note, str) and note
                    )
                )
                if candidate_reasons:
                    _add_review(
                        raw,
                        candidate_reasons,
                        candidate_notes or "규칙 날짜 후보의 검토 신호를 보존함.",
                    )
                continue
            if located:
                unresolved = _ambiguous_date()
                if postmark:
                    unresolved["notes"] = postmark
                _set_date_target(raw, field_name, unresolved)
                candidate_notes = " ".join(dict.fromkeys(
                    candidate["review_note"] for candidate in located
                    if candidate.get("review_note")
                ))
                _add_review(
                    raw,
                    list(dict.fromkeys(["normalization_uncertain", *(
                        reason for candidate in located for reason in candidate.get("review_reasons", [])
                    )])),
                    "같은 원문 표현의 규칙 후보와 Gemini 정규화가 달라 어느 값도 선택하지 않음."
                    + (f" {candidate_notes}" if candidate_notes else ""),
                )
            else:
                if _direct_date_evidence(gemini_value, quote):
                    if (
                        gemini_value.get("date_type") == "exact_datetime"
                        and not _is_valid_exact_datetime(gemini_value)
                    ):
                        _set_date_target(
                            raw,
                            field_name,
                            _ambiguous_date(),
                        )
                        _add_review(
                            raw,
                            ["normalization_uncertain"],
                            "원문 날짜 근거는 있으나 일시 정규화 구조가 "
                            "유효하지 않아 날짜를 확정하지 않음.",
                        )
                    else:
                        _add_review(
                            raw,
                            ["normalization_uncertain"],
                            "직접 원문 근거는 있으나 독립 규칙 정규화 후보가 없어 확인이 필요함.",
                        )
                elif _base_date_evidence(gemini_value, quote):
                    _set_date_target(raw, field_name, _ambiguous_date())
                    _add_review(
                        raw,
                        ["normalization_uncertain"],
                        "원문의 날짜 표현과 Gemini의 시간대 또는 상대기한 구성요소가 일치하지 않아 값을 선택하지 않음.",
                    )
                elif field_name in DATE_FIELDS and DATE_CONTEXT.search(quote):
                    raw["item_status"] = "insufficient_evidence"
                    raw["normalized_value"] = None
                    _add_review(
                        raw,
                        ["evidence_insufficient"],
                        "관련 원문은 있으나 제시된 날짜 값을 직접 확인할 수 없어 확정하지 않음.",
                    )
                elif field_name == "required_actions":
                    _set_date_target(raw, field_name, None)
                    _add_review(
                        raw,
                        ["normalization_uncertain"],
                        "실행사항의 원문에서 제시된 기한 값을 직접 확인할 수 없어 기한을 확정하지 않음.",
                    )
                else:
                    raise OutputValidationError(
                        "Gemini 날짜 값이 관련 원문 근거에 존재하지 않습니다.",
                        reason="DATE_VALUE_NOT_IN_SOURCE",
                    )
    return prepared


def _input_index(item: dict[str, Any], paragraphs: list[dict]) -> int | None:
    from ai.schedule_context import input_paragraph_index

    location = item.get("source_location")
    quote = item.get("evidence_quote")

    if not isinstance(location, dict) or not isinstance(quote, str):
        return None

    return input_paragraph_index(
        paragraphs,
        location,
        quote,
    )

def _candidate_id(candidate: dict[str, Any]) -> str | None:
    value = candidate.get("candidate_id")
    return value if isinstance(value, str) and value else None


def _candidate_iso(candidate: dict[str, Any]) -> str | None:
    normalized = candidate.get("normalized_value")
    if not isinstance(normalized, dict):
        return None
    start = normalized.get("start_iso")
    if isinstance(start, str):
        return start
    end = normalized.get("end_iso")
    if normalized.get("date_type") == "open_ended" and isinstance(end, str):
        return end
    return None


def _conflict_candidates(
    item: dict[str, Any],
    value: dict[str, Any],
    candidates: list[dict[str, Any]],
    paragraphs: list[dict],
) -> list[dict[str, Any]]:
    index = _input_index(item, paragraphs)
    values = set(value.get("conflict_values", []))
    if index is None or not values:
        return []
    local = _candidates_at(candidates, paragraphs, index, item.get("evidence_quote", ""))
    anchor_keys = {
        obligation_key(paragraphs, index, candidate.get("source_text"))
        for candidate in local
        if any(iso_equal(_candidate_iso(candidate), value) for value in values)
    }
    anchor_keys.discard(None)
    if not anchor_keys:
        fallback = obligation_key(paragraphs, index)
        if fallback is not None:
            anchor_keys.add(fallback)
    matched = []
    for candidate in candidates:
        source_text = candidate.get("source_text")
        if (
            not any(iso_equal(_candidate_iso(candidate), value) for value in values)
            or not isinstance(source_text, str)
        ):
            continue
        if any(
            obligation_key(paragraphs, candidate_index, source_text) in anchor_keys
            for candidate_index in _candidate_indices(candidate, paragraphs)
        ):
            matched.append(candidate)
    return matched


def _trace_records(
    original: dict[str, Any],
    result: dict[str, Any],
    document_input: dict[str, Any],
) -> list[dict[str, Any]]:
    paragraphs = document_input["paragraphs"]
    candidates = document_input.get("date_candidates", [])
    original_fields = original.get("fields", {}) if isinstance(original, dict) else {}
    records = []
    for field_name in FIELDS:
        raw_items = original_fields.get(field_name, [])
        if not isinstance(raw_items, list):
            raw_items = []
        for item_number, item in enumerate(result["fields"][field_name]):
            raw = raw_items[item_number] if item_number < len(raw_items) and isinstance(raw_items[item_number], dict) else None
            value = item.get("normalized_value")
            date_value = (
                value.get("due_date")
                if field_name == "required_actions" and isinstance(value, dict)
                else value if field_name in DATE_FIELDS else None
            )
            index = _input_index(item, paragraphs)
            located = (
                _target_candidates(
                    candidates,
                    paragraphs,
                    index,
                    item.get("evidence_quote", ""),
                    field_name,
                )
                if index is not None and isinstance(item.get("evidence_quote"), str)
                else []
            )
            if isinstance(date_value, dict) and date_value.get("date_type") == "conflict":
                located = _conflict_candidates(item, date_value, candidates, paragraphs)
            elif field_name not in DATE_FIELDS and not (
                field_name == "required_actions" and isinstance(date_value, dict)
            ):
                located = []
            compatible = [
                candidate
                for candidate in located
                if _date_values_compatible(
                    date_value,
                    candidate.get("normalized_value"),
                    allow_deadline_boundary=field_name
                    in {"final_deadlines", "required_actions"},
                )
            ]
            raw_date_value = _date_target(raw, field_name) if raw is not None else None
            if item.get("item_status") == "not_found":
                decision = MergeDecisionCode.NO_EXTRACTED_VALUE
            elif item.get("item_status") == "insufficient_evidence" or (
                isinstance(date_value, dict) and date_value.get("date_type") == "ambiguous"
            ) or (
                field_name == "required_actions"
                and isinstance(raw_date_value, dict)
                and date_value is None
            ):
                decision = MergeDecisionCode.NORMALIZATION_UNRESOLVED
            elif isinstance(date_value, dict) and date_value.get("date_type") == "conflict":
                decision = MergeDecisionCode.SOURCE_CONFLICT
            elif compatible:
                decision = MergeDecisionCode.RULE_GEMINI_AGREEMENT
                located = compatible
            elif field_name in DATE_FIELDS or (
                field_name == "required_actions" and isinstance(date_value, dict)
            ):
                decision = MergeDecisionCode.GEMINI_ONLY_DIRECT_EVIDENCE
            else:
                decision = MergeDecisionCode.GEMINI_CONTEXT_SELECTION
            decision_notes = {
                MergeDecisionCode.RULE_GEMINI_AGREEMENT: "규칙 후보와 Gemini 정규화가 일치함.",
                MergeDecisionCode.GEMINI_CONTEXT_SELECTION: "날짜 규칙 대상이 아닌 Gemini 문맥 분류를 유지함.",
                MergeDecisionCode.GEMINI_ONLY_DIRECT_EVIDENCE: "규칙 후보는 없지만 직접 원문 근거가 확인됨.",
                MergeDecisionCode.NO_EXTRACTED_VALUE: "완전한 문서에서 추출값과 대응 규칙 후보가 확인되지 않음.",
                MergeDecisionCode.NORMALIZATION_UNRESOLVED: "날짜 정규화를 확정할 수 없어 어느 값도 우선 선택하지 않음.",
                MergeDecisionCode.SOURCE_CONFLICT: "같은 의무의 서로 다른 원문 근거가 상충함.",
            }
            rule_values = [
                {
                    "candidate_id": _candidate_id(candidate),
                    "normalized_value": deepcopy(candidate.get("normalized_value")),
                }
                for candidate in located
            ]
            records.append(
                {
                    "record_id": f"MR-{len(records) + 1:03d}",
                    "field_name": field_name,
                    "item_id": item["item_id"],
                    "rule_candidate_ids": [
                        candidate_id
                        for candidate_id in (_candidate_id(candidate) for candidate in located)
                        if candidate_id is not None
                    ],
                    "decision_code": decision.value,
                    "decision_note": decision_notes[decision],
                    "evidence_location": deepcopy(item.get("source_location")),
                    "gemini_item_status": raw.get("item_status") if raw else None,
                    "gemini_value": deepcopy(raw.get("normalized_value")) if raw else None,
                    "rule_values": rule_values,
                    "final_item_status": item.get("item_status"),
                    "final_value": deepcopy(item.get("normalized_value")),
                }
            )
    return records


def _complete_explicit_application_steps(prepared: dict, document_input: dict) -> None:
    fields = prepared.get("fields", {})
    actions = fields.get("required_actions") if isinstance(fields, dict) else None
    if not isinstance(actions, list) or not all(isinstance(item, dict) for item in actions):
        return
    paragraphs = document_input.get("paragraphs", [])
    if not isinstance(paragraphs, list) or any(
        not isinstance(p, dict) or not isinstance(p.get("text"), str)
        or not isinstance(p.get("source_location"), dict) for p in paragraphs
    ):
        return
    workflows = []
    for index, paragraph in enumerate(paragraphs):
        first = APPLICATION_STEPS.fullmatch(paragraph["text"].strip())
        if first is None:
            continue
        final_index = index + 1
        if final_index < len(paragraphs) and paragraphs[final_index]["text"].strip() == "↓":
            final_index += 1
        if final_index >= len(paragraphs):
            continue
        final = paragraphs[final_index]
        if paragraph["source_location"].get("section") != final["source_location"].get("section"):
            continue
        last = FINAL_SUBMISSION_STEP.fullmatch(final["text"].strip())
        if last is not None:
            workflows.append([(index, kind, quote) for kind, quote in first.groupdict().items()]
                             + [(final_index, "submit", last["submit"])])
    if len(workflows) != 1:
        return
    for index, kind, quote in workflows[0]:
        if any(item.get("item_status") == "present" and item.get("paragraph_index") == index
               and ACTION_STEP_PATTERNS[kind].search(item["normalized_value"]["action"])
               for item in actions if isinstance(item.get("normalized_value"), dict)
               and isinstance(item["normalized_value"].get("action"), str)):
            continue
        actions.append({
            "item_status": "present", "paragraph_index": index,
            "source_value": quote, "evidence_quote": quote,
            "normalized_value": {
                "action": quote, "actor": "신청자", "mandatory": True,
                "timing_relation": "during_application",
            },
            "review_reasons": [], "review_note": None,
        })


def _prepare_labeled_schedules(intermediate, document_input, *, removed_deadline_sources=None):
    """Repair only field assignments supported by a unique quote and explicit label."""
    if not isinstance(intermediate, dict) or not isinstance(document_input, dict):
        return intermediate
    fields = intermediate.get("fields")
    paragraphs = document_input.get("paragraphs")
    candidates = document_input.get("date_candidates", [])
    if (not isinstance(fields, dict) or not isinstance(paragraphs, list)
            or any(not isinstance(p, dict) or not isinstance(p.get("text"), str) for p in paragraphs)
            or not isinstance(candidates, list)
            or any(not isinstance(fields.get(field), list) for field in DATE_FIELD_ORDER)):
        return intermediate
    prepared = deepcopy(intermediate)
    periods = prepared["fields"]["periods"]
    deadlines = prepared["fields"]["final_deadlines"]
    for item in deadlines[:]:
        grounded = _labeled_schedule(item, paragraphs)
        if grounded is None:
            continue
        index, quote, kind, is_range = grounded
        if kind == "event" or (kind == "activity" and not is_range):
            deadlines.remove(item)
            if removed_deadline_sources is not None:
                removed_deadline_sources.add(index)
        elif is_range:
            matching = _candidates_at(candidates, paragraphs, index, quote)
            value = item.get("normalized_value")
            if kind == "application" and isinstance(value, dict) and len(matching) == 1 and any(
                isinstance(candidate.get("normalized_value"), dict)
                and candidate["normalized_value"].get("date_type") == "date_range"
                and not candidate.get("review_required")
                and _date_values_compatible(value, range_end_value(candidate["normalized_value"]),
                                            allow_deadline_boundary=True)
                for candidate in matching
            ):
                continue
            if value is None or kind == "activity" or (
                isinstance(value, dict) and value.get("date_type") == "date_range"
            ):
                deadlines.remove(item)
                if removed_deadline_sources is not None:
                    removed_deadline_sources.add(index)
                if kind == "activity" and isinstance(value, dict) and value.get("date_type") != "date_range":
                    item.update(item_status="insufficient_evidence", normalized_value=None)
                    _add_review(item, ["evidence_insufficient", "normalization_uncertain"],
                                "활동 범위의 한 날짜를 신청 마감일로 볼 수 없습니다.")
                periods.append(item)
    retained = []
    for item in periods[:]:
        grounded = _labeled_schedule(item, paragraphs)
        if grounded is None:
            retained.append(item)
            continue
        index, quote, kind, is_range = grounded
        if kind == "event" or not is_range:
            retained.append(item)
            continue
        matching = _candidates_at(candidates, paragraphs, index, quote)
        if len(matching) != 1 or matching[0].get("review_required"):
            retained.append(item)
            continue
        value = matching[0].get("normalized_value")
        if not isinstance(value, dict) or value.get("date_type") != "date_range":
            retained.append(item)
            continue
        if item.get("item_status") == "insufficient_evidence" and item.get("normalized_value") is None:
            reasons = item.get("review_reasons")
            if isinstance(reasons, list) and set(reasons) <= {"evidence_insufficient", "normalization_uncertain"}:
                item.update(item_status="present", normalized_value=deepcopy(value),
                            review_reasons=[], review_note=None)
        # Deduplicate only identical readings of the same verified occurrence.
        if item.get("normalized_value") != value or item.get("review_reasons") or item not in retained:
            retained.append(item)
    periods[:] = retained
    return prepared


def _labeled_schedule(item, paragraphs):
    if not isinstance(item, dict) or item.get("item_status") not in {"present", "insufficient_evidence"}:
        return None
    index = item.get("paragraph_index")
    quote = item.get("evidence_quote")
    if type(index) is not int or not 0 <= index < len(paragraphs) or not isinstance(quote, str):
        return None
    resolved = resolve_evidence_quote(paragraphs, index, quote)
    if resolved.quote is None or not contains_text(resolved.quote, item.get("source_value")):
        return None
    text = paragraphs[resolved.paragraph_index]["text"]
    kind, is_range = labeled_date(text)
    if kind is None:
        return None
    span = next(EXPRESSION.finditer(text))
    if not contains_text(resolved.quote, span[0]):
        return None
    return resolved.paragraph_index, resolved.quote, kind, is_range


def merge_extraction(
    intermediate: dict[str, Any],
    document_input: dict[str, Any],
    *,
    evidence_trace: dict[str, EvidenceDiagnostic] | None = None,
    validate_result: bool = True,
) -> HybridMergeResult:
    """Gemini 중간값과 규칙 후보를 결합하고 응답 밖 추적을 반환한다.

    ``validate_result``는 기존 서비스 호출의 기본값인 ``True``를 유지한다.
    평가 경로가 결합 직후의 V1을 보존해야 할 때만 ``False``를 사용하며, 이
    경우에도 review-first 결합과 후보 근거 선택은 수행하고 최종 스키마·원문·
    교차 필드 검증만 호출자에게 위임한다.
    """
    removed_deadline_sources: set[int] = set()
    prepared = _prepare_review_first(
        _prepare_labeled_schedules(intermediate, document_input, removed_deadline_sources=removed_deadline_sources),
        document_input,
    )
    _complete_explicit_application_steps(prepared, document_input)
    fields = prepared.get("fields")
    repeated_restrictions = (
        flag_uncovered_eligibility_restrictions(fields, document_input.get("paragraphs", []))
        if isinstance(fields, dict) else []
    )
    qualifier_sources = (
        preserve_source_qualifiers(fields, document_input.get("paragraphs", []))
        if isinstance(fields, dict) else []
    )
    deadlines = fields.get("final_deadlines") if isinstance(fields, dict) else None
    if isinstance(deadlines, list):
        # Collapse exact copies before final IDs and references are allocated.
        fields["final_deadlines"] = [
            item for i, item in enumerate(deadlines) if item not in deadlines[:i]
        ]

    source_trace: dict[str, int] = {}

    result = normalize_extraction(
        prepared,
        document_input,
        date_candidate_policy=DateCandidatePolicy.REVIEW_FIRST,
        source_trace=source_trace,
        evidence_trace=evidence_trace,
        removed_deadline_sources=frozenset(removed_deadline_sources),
    )
    if validate_result:
        # 순환 import를 피하면서 기존 Gemini 성공 경로와 동일한 스키마·lint를 재사용한다.
        from ai.gemini_extractor import validate_extraction_result

        validate_extraction_result(result)
        validate_grounding(
            result,
            document_input,
            date_candidate_policy=DateCandidatePolicy.REVIEW_FIRST,
            source_trace=source_trace,
        )
        validate_cross_field_consistency(result)
    return HybridMergeResult(
        result=result,
        merge_trace={
            "trace_version": "0.1.0",
            "date_candidate_policy": DateCandidatePolicy.REVIEW_FIRST.value,
            "validation": "performed" if validate_result else "deferred",
            "records": _trace_records(intermediate, result, document_input),
            **({"repeated_eligibility_sources": repeated_restrictions} if repeated_restrictions else {}),
            **({"document_qualifier_sources": qualifier_sources} if qualifier_sources else {}),
        },
        source_trace=source_trace,

    )
