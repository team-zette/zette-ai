"""Project adapted input for Gemini without changing server-side evidence."""

import json
import os

from ai.extraction_errors import ExtractionConfigError, ExtractionInputError


INPUT_MODE_ENV = "ZETTE_GEMINI_INPUT_MODE"
CONTEXT_LOCATION_KEYS = ("page", "section", "table_index", "cell")


def _valid_index(index, count):
    return type(index) is int and 0 <= index < count


def _validate_references(paragraphs, candidates):
    for index, paragraph in enumerate(paragraphs):
        reference = paragraph.get("input_index")
        if not _valid_index(reference, len(paragraphs)) or reference != index:
            raise ExtractionInputError(
                "모델 입력 문단 참조가 문단 순서와 일치하지 않습니다.",
                reason="INVALID_DOCUMENT_INPUT",
            )
    seen = set()
    for candidate in candidates:
        candidate_id = candidate.get("candidate_id")
        primary = candidate.get("input_index")
        aliases = candidate.get("input_indices")
        if (
            not isinstance(candidate_id, str) or not candidate_id or candidate_id in seen
            or not _valid_index(primary, len(paragraphs))
            or not isinstance(aliases, list)
            or not all(_valid_index(index, len(paragraphs)) for index in aliases)
            or primary not in aliases or len(set(aliases)) != len(aliases)
        ):
            raise ExtractionInputError(
                "모델 입력 날짜 후보의 ID 또는 문단 참조가 올바르지 않습니다.",
                reason="INVALID_DOCUMENT_INPUT",
            )
        seen.add(candidate_id)


def _compact_paragraph(paragraph):
    projected = {key: value for key, value in paragraph.items() if key != "source_location"}
    location = paragraph.get("source_location") or {}
    context = {key: location[key] for key in CONTEXT_LOCATION_KEYS if location.get(key) is not None}
    if context:
        projected["source_location"] = context
    return projected


def serialize_gemini_input(document_input, *, adapted, mode=None):
    """Keep all ordered text and references; store detailed locations only on the server."""
    if not adapted:
        return json.dumps(document_input, ensure_ascii=False)

    mode = os.getenv(INPUT_MODE_ENV, "compact") if mode is None else mode
    if mode not in {"compact", "full"}:
        raise ExtractionConfigError("Gemini 입력 모드가 올바르지 않습니다.", reason="INVALID_INPUT_MODE")

    paragraphs = document_input["paragraphs"]
    candidates = document_input["date_candidates"]
    _validate_references(paragraphs, candidates)
    if mode == "full":
        return json.dumps(document_input, ensure_ascii=False)

    projected = {
        **document_input,
        "paragraphs": [_compact_paragraph(p) for p in paragraphs],
        "date_candidates": [
            {key: value for key, value in candidate.items() if key != "source_location"}
            for candidate in candidates
        ],
    }
    return json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
