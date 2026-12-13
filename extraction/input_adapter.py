"""공통 문서와 전처리 청크를 추출 입력·원문 위치로 연결한다."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from enum import Enum
import json
import re
from time import perf_counter
from typing import Any

from ai.date_value_utils import canonical_iso
from ai.extraction_errors import EvidenceDiagnostic, OutputValidationError
from ai.schedule_context import OUTLINE_PREFIX, input_paragraph_index, notice_scopes, obligation_key, recruitment_round
from ai.text_utils import text_ranges
from extraction.date_rules import EXPRESSION, DateCandidate, extract_date_candidates
from preprocessing import chunk_document, clean_document, recover_chunk, recover_source


class PreprocessingMode(str, Enum):
    """추출 입력을 구성할 때 사용할 원문 경계."""

    OFF = "OFF"
    ON = "ON"


class InputFailureKind(str, Enum):
    """입력 구성 실패를 기존 실패 계약으로 연결하는 원인."""

    INPUT_VALIDATION = "input_validation"
    PARSING = "parsing"
    OCR = "ocr"
    PREPROCESSING = "preprocessing"
    TIMEOUT = "timeout"


@dataclass(frozen=True)
class ExtractionInputConfig:
    """전처리 경계를 전환하는 불변 실행 설정."""

    preprocessing_mode: PreprocessingMode = PreprocessingMode.ON
    budget: int | None = None
    measure: Callable[[str], int] | None = None
    template: Mapping[str, Any] | None = None
    annotations: Mapping[str, Any] | None = None
    contexts: Mapping[str, Any] | None = None
    timezone_name: str | None = "Asia/Seoul"
    deadline_exceeded: bool = False
    partial_coverage_contract_enabled: bool = False


@dataclass(frozen=True)
class ExtractionInputAdapterResult:
    """추출 입력과 운영 응답 밖 내부 추적 정보를 분리한 결과."""

    status: str
    document_input: dict[str, Any]
    trace: dict[str, Any]
    failure: dict[str, Any] | None
    _recovery_context: dict[str, Any] | None = field(
        default=None,
        repr=False,
        compare=False,
    )


class SourceRestorationError(OutputValidationError):
    """정제 인용을 하나의 연속 원문 근거로 복원할 수 없는 경우."""

    def __init__(self, message: str, *, detail: str = "invalid_restoration_context",
                 candidate_count: int | None = None):
        super().__init__(
            message, reason="SOURCE_RESTORATION_FAILED",
            diagnostic=EvidenceDiagnostic(restoration_reason=detail, candidate_count=candidate_count),
        )


FAILURE_DEFINITIONS: dict[InputFailureKind, dict[str, Any]] = {
    InputFailureKind.INPUT_VALIDATION: {
        "category": "input_validation",
        "code": "INPUT_VALIDATION_FAILED",
        "message": "분석 입력의 파일 접근 또는 형식 조건을 확인할 수 없습니다.",
        "retryable": False,
        "requires_reupload": True,
        "failed_stage": "input_validation",
    },
    InputFailureKind.PARSING: {
        "category": "parsing",
        "code": "PARSING_FAILED",
        "message": "문서에서 완전한 분석 범위를 구성할 수 없습니다.",
        "retryable": False,
        "requires_reupload": True,
        "failed_stage": "parsing",
    },
    InputFailureKind.OCR: {
        "category": "ocr",
        "code": "OCR_FAILED",
        "message": "OCR이 분석에 필요한 텍스트를 구성하지 못했습니다.",
        "retryable": True,
        "requires_reupload": False,
        "failed_stage": "ocr",
    },
    InputFailureKind.PREPROCESSING: {
        "category": "internal",
        "code": "INTERNAL_ERROR",
        "message": "전처리에서 완전한 추출 입력과 원문 매핑을 구성할 수 없습니다.",
        "retryable": False,
        "requires_reupload": False,
        "failed_stage": "preprocessing",
    },
    InputFailureKind.TIMEOUT: {
        "category": "timeout",
        "code": "EXECUTION_TIMEOUT",
        "message": "입력 구성 중 실행 제한시간에 도달했습니다.",
        "retryable": True,
        "requires_reupload": False,
        "failed_stage": "preprocessing",
    },
}


def map_input_failure(kind: InputFailureKind) -> dict[str, Any]:
    """입력 실패 원인을 기존 실패 계약의 error 객체로 변환한다."""
    return deepcopy(FAILURE_DEFINITIONS[kind])


def _parser_failure_kind(document: dict[str, Any]) -> InputFailureKind:
    code = document.get("error", {}).get("code")
    if code == "EXECUTION_TIMEOUT":
        return InputFailureKind.TIMEOUT
    if code == "OCR_FAILED":
        return InputFailureKind.OCR
    if code in {"FILE_NOT_FOUND", "UNSUPPORTED_FILE_TYPE"}:
        return InputFailureKind.INPUT_VALIDATION
    return InputFailureKind.PARSING


def _empty_document_input() -> dict[str, Any]:
    return {
        "document_complete": False,
        "paragraphs": [],
        "date_candidates": [],
        "coverage": {"status": "partial", "issues": [], "warning_links": []},
    }


def _failure_result(
    kind: InputFailureKind,
    mode: PreprocessingMode,
    reasons: list[str],
    *,
    document_input: dict[str, Any] | None = None,
    paragraph_sources: list[dict[str, Any]] | None = None,
    ocr_warnings: list[dict[str, Any]] | None = None,
) -> ExtractionInputAdapterResult:
    payload = deepcopy(document_input or _empty_document_input())
    payload["document_complete"] = False
    return ExtractionInputAdapterResult(
        status="failure",
        document_input=payload,
        failure=map_input_failure(kind),
        trace={
            "adapter_version": "0.1.0",
            "preprocessing_mode": mode.value,
            "not_found_allowed": False,
            "incompleteness_reasons": list(dict.fromkeys(reasons)),
            "paragraph_sources": deepcopy(paragraph_sources or []),
            "ocr_warnings": deepcopy(ocr_warnings or []),
        },
        _recovery_context=None,
    )


def _validate_config(config: ExtractionInputConfig) -> None:
    if not isinstance(config.preprocessing_mode, PreprocessingMode):
        raise ValueError("preprocessing_mode은 PreprocessingMode여야 합니다.")
    if type(config.deadline_exceeded) is not bool:
        raise ValueError("deadline_exceeded는 불리언이어야 합니다.")
    if type(config.partial_coverage_contract_enabled) is not bool:
        raise ValueError("partial_coverage_contract_enabled는 불리언이어야 합니다.")
    if config.timezone_name not in (None, "Asia/Seoul"):
        raise ValueError("시간대 정책은 None 또는 Asia/Seoul이어야 합니다.")
    if config.preprocessing_mode == PreprocessingMode.ON:
        if type(config.budget) is not int or config.budget <= 0:
            raise ValueError("전처리 ON에는 양수 입력 예산이 필요합니다.")
        if not callable(config.measure):
            raise ValueError("전처리 ON에는 입력 계측 함수가 필요합니다.")


def _source_fragments_for_raw(
    element: dict[str, Any],
    start: int = 0,
    end: int | None = None,
) -> dict[str, Any]:
    """공통 원문 요소 선택 범위의 span 연속성과 위치를 확인한다."""
    text = element.get("text")
    if end is None and isinstance(text, str):
        end = len(text)
    if (
        not isinstance(text, str)
        or type(start) is not int
        or type(end) is not int
        or not 0 <= start < end <= len(text)
    ):
        return {"status": "invalid_selection", "evidence_quote": None, "source_fragments": []}
    fragments = []
    cursor = 0
    try:
        for index, span in enumerate(element["source_spans"]):
            bounds = span["text_range"]
            span_start, span_end = bounds["start"], bounds["end"]
            if not (
                type(span_start) is int
                and type(span_end) is int
                and span_start == cursor
                and span_start < span_end <= len(text)
                and isinstance(span["position"], dict)
            ):
                raise ValueError
            left, right = max(start, span_start), min(end, span_end)
            if left < right:
                fragments.append(
                    {
                        "span_index": index,
                        "text_range": {"start": left, "end": right},
                        "position": deepcopy(span["position"]),
                        "extraction_method": span.get("extraction_method"),
                    }
                )
            cursor = span_end
        if cursor != len(text) or not fragments:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return {"status": "mapping_unavailable", "evidence_quote": None, "source_fragments": []}
    return {
        "status": "mapped",
        "mapping_precision": "exact",
        "raw_range": {"start": start, "end": end},
        "evidence_quote": text[start:end],
        "source_fragments": fragments,
        "review_required": False,
        "review_reasons": [],
        "review_note": None,
    }


def _element_in_table(document: dict[str, Any], element_id: str) -> bool:
    elements = {element["element_id"]: element for element in document["elements"]}
    element = elements[element_id]
    while element is not None:
        if element.get("kind") in {"table", "cell"}:
            return True
        parent_id = element.get("parent_id")
        element = elements.get(parent_id) if parent_id is not None else None
    return False


def _common_value(positions: list[dict[str, Any]], key: str) -> Any:
    values = [position.get(key) for position in positions]
    return values[0] if all(value == values[0] for value in values) else None


def _document_scope(note: str) -> dict[str, Any]:
    return {
        "locator_type": "document_scope",
        "page": None,
        "section": None,
        "paragraph_index": None,
        "table_index": None,
        "cell": None,
        "image_region": None,
        "locator_text": None,
        "location_note": note,
    }


def _project_location(
    document: dict[str, Any],
    element_id: str,
    fragments: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
    """연속 인용의 공통 위치만 성공 계약 source_location으로 투영한다."""
    if not fragments:
        return None, {}, "mapping_unavailable"
    positions = [fragment.get("position") for fragment in fragments]
    if any(not isinstance(position, dict) for position in positions):
        return None, {}, "mapping_unavailable"
    position = {
        key: _common_value(positions, key)
        for key in (
            "surface_id",
            "page",
            "section",
            "paragraph_index",
            "table_index",
            "cell",
            "region",
        )
    }
    position["note"] = None
    file_type = document["file_type"]
    in_table = _element_in_table(document, element_id)
    surfaces = {surface["surface_id"]: surface for surface in document.get("surfaces", [])}
    surface = surfaces.get(position.get("surface_id"))
    region = position.get("region")
    has_position = any(
        position.get(key) is not None
        for key in ("page", "section", "paragraph_index", "table_index", "cell")
    )

    if (
        file_type == "image"
        and isinstance(region, dict)
        and isinstance(surface, dict)
        and surface.get("unit") == "pixel"
    ):
        locator_type = "image_region"
    elif file_type == "pdf" and position.get("page") is not None:
        locator_type = "pdf_table" if in_table else "pdf_text"
    elif file_type == "docx" and has_position:
        locator_type = "docx_table_cell" if in_table else "docx_paragraph"
    elif file_type == "hwp" and has_position:
        locator_type = "hwp_section"
    elif not any(
        original.get(key) is not None
        for original in positions
        for key in (
            "page",
            "section",
            "paragraph_index",
            "table_index",
            "cell",
            "region",
        )
    ):
        note = "원문 인용은 복원했지만 세부 위치를 확보하지 못했습니다."
        return _document_scope(note), {
            "review_required": True,
            "review_reasons": ["other"],
            "review_note": note,
        }, None
    else:
        return None, {}, "multiple_source_locations"

    location = {
        "locator_type": locator_type,
        "page": position.get("page"),
        "section": position.get("section"),
        "paragraph_index": position.get("paragraph_index"),
        "table_index": position.get("table_index"),
        "cell": position.get("cell"),
        "image_region": None,
        "locator_text": None,
        "location_note": None,
    }
    notes = list(
        dict.fromkeys(
            original["note"]
            for original in positions
            if isinstance(original.get("note"), str) and original["note"]
        )
    )
    if locator_type == "image_region":
        location["image_region"] = {**region, "unit": "pixel"}
    elif isinstance(region, dict):
        notes.append("PDF point 영역은 결과 위치 계약에 옮기지 않고 내부 추적에 보존합니다.")
    if len(fragments) > 1:
        notes.append(
            f"연속 인용을 구성한 {len(fragments)}개 source part의 공통 위치이며 "
            "세부 문자 범위는 내부 추적에 보존합니다."
        )
        differing = [
            key
            for key in (
                "surface_id",
                "page",
                "section",
                "paragraph_index",
                "table_index",
                "cell",
                "region",
            )
            if any(
                original.get(key) != positions[0].get(key)
                for original in positions[1:]
            )
        ]
        if differing:
            notes.append(
                "source part 사이에 다른 세부 위치는 공통 위치에 포함하지 않았습니다: "
                + ", ".join(differing)
            )
    location["location_note"] = " ".join(dict.fromkeys(notes)) or None
    return location, {
        "review_required": False,
        "review_reasons": [],
        "review_note": None,
    }, None


def _merge_review(
    recovery: dict[str, Any],
    projected: dict[str, Any],
) -> dict[str, Any]:
    reasons = list(
        dict.fromkeys(
            list(recovery.get("review_reasons", []))
            + list(projected.get("review_reasons", []))
        )
    )
    notes = [
        note
        for note in (recovery.get("review_note"), projected.get("review_note"))
        if isinstance(note, str) and note
    ]
    return {
        "review_required": bool(reasons),
        "review_reasons": reasons,
        "review_note": " ".join(notes) or None,
    }


def _raw_paragraphs(
    document: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    paragraphs: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    reasons: list[str] = []
    for element in document.get("elements", []):
        text = element.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        recovery = _source_fragments_for_raw(element)
        if recovery["status"] != "mapped":
            reasons.append("mapping_unavailable")
            continue
        location, projected, error = _project_location(
            document,
            element["element_id"],
            recovery["source_fragments"],
        )
        if error is not None or location is None:
            reasons.append(error or "mapping_unavailable")
            continue
        review = _merge_review(recovery, projected)
        paragraph_index = len(paragraphs)
        paragraphs.append(
            {
                "input_index": paragraph_index,
                "text": text,
                "source_location": location,
            }
        )
        traces.append(
            {
                "paragraph_index": paragraph_index,
                "recovery_method": "common_document",
                "element_id": element["element_id"],
                "source_refs": [element.get("source_ref")],
                "pages": sorted(
                    {
                        fragment["position"].get("page")
                        for fragment in recovery["source_fragments"]
                        if fragment["position"].get("page") is not None
                    }
                ),
                "source_part_count": len(recovery["source_fragments"]),
                **review,
            }
        )
    return paragraphs, traces, reasons


def _chunk_paragraphs(
    result: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    paragraphs: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    reasons: list[str] = []
    document = result["document"]
    elements = {element["element_id"]: element for element in document["elements"]}
    for chunk in result["chunking"]["chunks"]:
        for part in chunk["parts"]:
            if part["role"] == "synthetic":
                continue
            chunk_recovery = recover_chunk(
                result,
                document_id=result["document_id"],
                chunk_id=chunk["chunk_id"],
                chunk_range=part["chunk_range"],
            )
            source_recovery = recover_source(
                result,
                document_id=result["document_id"],
                element_id=part["source"]["element_id"],
                cleaned_range=part["view_range"],
            )
            comparable_keys = (
                "status",
                "mapping_precision",
                "raw_range",
                "evidence_quote",
                "source_fragments",
                "review_required",
                "review_reasons",
                "review_note",
            )
            if any(chunk_recovery.get(key) != source_recovery.get(key) for key in comparable_keys):
                reasons.append("recovery_mismatch")
                continue
            if chunk_recovery.get("status") != "mapped" or not chunk_recovery.get("source_fragments"):
                reasons.append("mapping_unavailable")
                continue

            element_id = part["source"]["element_id"]
            location, projected, error = _project_location(
                document,
                element_id,
                chunk_recovery["source_fragments"],
            )
            if error is not None or location is None:
                reasons.append(error or "mapping_unavailable")
                continue
            start, end = part["chunk_range"]["start"], part["chunk_range"]["end"]
            text = chunk["text"][start:end]
            if not text:
                continue
            review = _merge_review(chunk_recovery, projected)
            element = elements[element_id]
            paragraph_index = len(paragraphs)
            paragraphs.append(
                {
                    "input_index": paragraph_index,
                    "text": text,
                    "source_location": location,
                }
            )
            traces.append(
                {
                    "paragraph_index": paragraph_index,
                    "recovery_method": "recover_chunk+recover_source",
                    "chunk_id": chunk["chunk_id"],
                    "chunk_range": deepcopy(part["chunk_range"]),
                    "view_range": deepcopy(part["view_range"]),
                    "role": part["role"],
                    "element_id": element_id,
                    "source_refs": [element.get("source_ref")],
                    "pages": sorted(
                        {
                            fragment["position"].get("page")
                            for fragment in chunk_recovery["source_fragments"]
                            if fragment["position"].get("page") is not None
                        }
                    ),
                    "source_part_count": len(chunk_recovery["source_fragments"]),
                    **review,
                }
            )
    return paragraphs, traces, reasons


def _warning_linked_to_trace(warning: dict[str, Any], trace: dict[str, Any]) -> bool:
    warning_refs = [ref for ref in warning.get("source_refs", []) if isinstance(ref, str)]
    trace_refs = [ref for ref in trace.get("source_refs", []) if isinstance(ref, str)]
    if any(
        warning_ref == trace_ref
        or trace_ref.startswith(f"{warning_ref}.")
        or trace_ref.startswith(f"{warning_ref}[")
        for warning_ref in warning_refs
        for trace_ref in trace_refs
    ):
        return True
    if warning_refs:
        return False
    page = warning.get("page")
    return type(page) is int and page in trace.get("pages", [])


def _link_ocr_warnings(
    document: dict[str, Any],
    paragraph_sources: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    linked = []
    for warning in document.get("ocr_warnings", []):
        if not isinstance(warning, dict):
            linked.append(
                {
                    "warning_type": "UNKNOWN",
                    "page": None,
                    "source_refs": [],
                    "link_status": "unlinked",
                    "paragraph_indices": [],
                }
            )
            continue
        indices = [
            trace["paragraph_index"]
            for trace in paragraph_sources
            if _warning_linked_to_trace(warning, trace)
        ]
        linked.append(
            {
                "warning_type": warning.get("type", "UNKNOWN"),
                "page": warning.get("page") if type(warning.get("page")) is int else None,
                "source_refs": [
                    ref for ref in warning.get("source_refs", []) if isinstance(ref, str)
                ],
                "link_status": "linked" if indices else "unlinked",
                "paragraph_indices": indices,
            }
        )
    return linked


def _verified_numeric_warning_sources(
    document: dict[str, Any],
    paragraph_sources: list[dict[str, Any]],
    paragraphs: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """숫자 충돌 경고의 두 후보가 실제 모델 입력에 있는지 내부적으로 확인한다.

    이 결과는 모델 입력이나 외부 응답으로 노출하지 않는다. 각각의 native/OCR
    문자열이 연결된 문단에 실제로 존재할 때만 후속 결과 봉투가 복수 근거로
    사용할 수 있다. 한쪽이라도 확인되지 않으면 값은 유지할 근거가 충분하지
    않다는 것을 정규화 단계에 전달한다.
    """
    records: list[list[dict[str, Any]]] = []
    warnings = document.get("ocr_warnings", [])
    if not isinstance(warnings, list):
        return records
    for warning in warnings:
        verified: list[dict[str, Any]] = []
        if isinstance(warning, dict) and warning.get("type") == "NUMERIC_CONFLICT":
            linked_traces = [
                trace
                for trace in paragraph_sources
                if _warning_linked_to_trace(warning, trace)
            ]
            for source_type, key in (("native", "native_text"), ("ocr", "ocr_text")):
                value = warning.get(key)
                if not isinstance(value, str) or not value.strip():
                    continue
                for trace in linked_traces:
                    index = trace.get("paragraph_index")
                    if (
                        type(index) is int
                        and 0 <= index < len(paragraphs)
                        and value in paragraphs[index].get("text", "")
                    ):
                        verified.append(
                            {
                                "source_type": source_type,
                                "paragraph_index": index,
                                "source_text": value,
                            }
                        )
                        break
        records.append(verified)
    return records


def _attach_verified_warning_counts(
    warnings: list[dict[str, Any]],
    source_sets: list[list[dict[str, Any]]],
) -> None:
    """안전한 경고 추적에 검증된 숫자 근거 개수만 덧붙인다."""
    for warning, sources in zip(warnings, source_sets):
        if warning.get("warning_type") == "NUMERIC_CONFLICT":
            warning["verified_source_count"] = len(sources)


def _coverage_location(warning: dict[str, Any]) -> dict[str, Any]:
    """OCR 누락 범위의 안전한 위치만 만든다.

    경고의 원문 문자열이나 내부 source_ref는 결과 계약으로 옮기지 않는다.
    페이지가 확인되면 페이지 위치를, 그렇지 않으면 문서 범위를 사용한다.
    """
    page = warning.get("page")
    if type(page) is int and page >= 1:
        return {
            "locator_type": "pdf_text",
            "page": page,
            "section": None,
            "paragraph_index": None,
            "table_index": None,
            "cell": None,
            "image_region": None,
            "locator_text": None,
            "location_note": "해당 페이지의 OCR 범위가 불완전합니다.",
        }
    return _document_scope("OCR 범위가 불완전하여 문서 전체 존재 여부를 확인할 수 없습니다.")


def _coverage_from_warnings(warnings: list[dict[str, Any]]) -> dict[str, Any]:
    """부분 OCR 실패만 분석 범위 불완전으로 승격한다."""
    issues = [
        {
            "reason": "partial_ocr_failure",
            "source_location": _coverage_location(warning),
        }
        for warning in warnings
        if warning.get("warning_type") == "PARTIAL_OCR_FAILURE"
    ]
    return {
        "status": "partial" if issues else "complete",
        "issues": issues,
        # 정규화 단계에서 실제 영향 항목만 검토 대상으로 만드는 내부 연결이다.
        # 결과 봉투에는 status와 issues만 공개한다.
        "warning_links": [
            {
                "warning_type": warning.get("warning_type"),
                "paragraph_indices": deepcopy(warning.get("paragraph_indices", [])),
                "link_status": warning.get("link_status"),
                "verified_source_count": warning.get("verified_source_count", 0),
            }
            for warning in warnings
            if warning.get("warning_type") in {"NUMERIC_CONFLICT", "PARTIAL_OCR_FAILURE"}
        ],
    }


def _recover_input_selection(
    adapted: ExtractionInputAdapterResult,
    paragraph_index: int,
    start: int,
    end: int,
) -> dict[str, Any]:
    """모델 입력 문단의 선택 범위를 연속 원문과 최종 위치로 복원한다."""
    context = adapted._recovery_context
    if adapted.status != "ready" or context is None:
        raise SourceRestorationError("완전한 추출 입력의 복원 컨텍스트가 필요합니다.", detail="missing_recovery_context")
    paragraphs = adapted.document_input["paragraphs"]
    if (
        type(paragraph_index) is not int
        or not 0 <= paragraph_index < len(paragraphs)
        or type(start) is not int
        or type(end) is not int
        or not 0 <= start < end <= len(paragraphs[paragraph_index]["text"])
    ):
        raise SourceRestorationError("유효한 입력 문단 문자 범위가 필요합니다.", detail="invalid_input_range")
    traces = [
        trace
        for trace in adapted.trace["paragraph_sources"]
        if trace.get("paragraph_index") == paragraph_index
    ]
    if len(traces) != 1:
        raise SourceRestorationError("입력 문단의 원문 추적 정보를 확인할 수 없습니다.", detail="invalid_paragraph_trace")
    trace = traces[0]
    document = context["document"]
    element_id = trace["element_id"]
    if adapted.trace["preprocessing_mode"] == PreprocessingMode.ON.value:
        processed = context.get("processed")
        chunk_start = trace["chunk_range"]["start"]
        recovery = recover_chunk(
            processed,
            document_id=processed["document_id"],
            chunk_id=trace["chunk_id"],
            chunk_range={"start": chunk_start + start, "end": chunk_start + end},
        )
    else:
        elements = [
            element for element in document["elements"] if element["element_id"] == element_id
        ]
        if len(elements) != 1:
            raise SourceRestorationError("원문 요소를 고유하게 확인할 수 없습니다.", detail="ambiguous_source_element")
        recovery = _source_fragments_for_raw(elements[0], start, end)
    if recovery.get("status") != "mapped" or not recovery.get("source_fragments"):
        raise SourceRestorationError("선택 범위를 연속 원문 근거로 복원할 수 없습니다.", detail="noncontiguous_source_mapping")
    location, projected, error = _project_location(
        document,
        element_id,
        recovery["source_fragments"],
    )
    if error is not None or location is None:
        raise SourceRestorationError("선택 범위에 하나의 유효한 원문 위치가 없습니다.", detail="invalid_source_location")
    return {
        "evidence_quote": recovery["evidence_quote"],
        "source_location": location,
        "raw_range": deepcopy(recovery["raw_range"]),
        "source_fragments": deepcopy(recovery["source_fragments"]),
        "element_id": element_id,
        "source_refs": deepcopy(trace.get("source_refs", [])),
        **_merge_review(recovery, projected),
    }


def _append_review_note(existing: str | None, note: str | None) -> str:
    notes = [value for value in (existing, note) if isinstance(value, str) and value]
    return " ".join(dict.fromkeys(notes))


def _mark_cross_paragraph_periods(records: list[dict[str, Any]]) -> None:
    """인접 문단의 열린 기간 경계를 하나의 확정 범위로 연결하지 않는다."""
    by_paragraph: dict[int, list[dict[str, Any]]] = {}
    for record in records:
        by_paragraph.setdefault(record["input_index"], []).append(record)

    note = "문단 경계를 넘는 기간 표현은 자동 연결하지 않습니다."
    for paragraph_index, left_records in by_paragraph.items():
        right_records = by_paragraph.get(paragraph_index + 1, [])
        left_open = [
            record
            for record in left_records
            if isinstance(record["candidate"].get("normalized_value"), dict)
            and record["candidate"]["normalized_value"].get("date_type") == "open_ended"
            and record["candidate"]["normalized_value"].get("start_iso") is not None
            and record["candidate"]["normalized_value"].get("end_iso") is None
            and record["candidate"]["source_text"].rstrip().endswith("부터")
        ]
        right_open = [
            record
            for record in right_records
            if isinstance(record["candidate"].get("normalized_value"), dict)
            and record["candidate"]["normalized_value"].get("date_type") == "open_ended"
            and record["candidate"]["normalized_value"].get("start_iso") is None
            and record["candidate"]["normalized_value"].get("end_iso") is not None
            and record["candidate"]["source_text"].rstrip().endswith("까지")
        ]
        if not left_open or not right_open:
            continue
        for record in left_open + right_open:
            candidate = record["candidate"]
            reasons = candidate["review_reasons"]
            if "normalization_uncertain" not in reasons:
                reasons.append("normalization_uncertain")
            candidate["review_required"] = True
            candidate["review_note"] = _append_review_note(candidate["review_note"], note)


_INTAKE_RANGE_LABEL = re.compile(
    r"(?:공고및|모집및)?(?:(?:서류|지원|신청)?접수(?:기간|일정)?|신청기간|모집기간)"
)
_MONTH_DAY = re.compile(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일")


def _verified_intake_years(paragraphs: list[dict]) -> dict[int, dict[int, int]]:
    """Use only corroborating intake ranges with both calendar endpoints in common."""
    if not any(re.search(r"['’‘]\d{2}\s*년", paragraph["text"]) for paragraph in paragraphs):
        return {}
    ranges = []
    explicit: dict[tuple, set[int]] = {}
    scopes = notice_scopes(paragraphs)
    for index, paragraph in enumerate(paragraphs):
        for match in EXPRESSION.finditer(paragraph["text"]):
            if not match["right"]:
                continue
            label = paragraph["text"][:match.start()].rstrip().rstrip(":：")
            label = OUTLINE_PREFIX.sub("", label)
            if not _INTAKE_RANGE_LABEL.fullmatch(re.sub(r"\s+", "", label)):
                continue
            left, right = _MONTH_DAY.search(match["left"]), _MONTH_DAY.search(match["right"])
            if left is None or right is None:
                continue
            edges = tuple(tuple(map(int, edge.groups())) for edge in (left, right))
            if edges[0] > edges[1] or re.match(r"['’‘]?\d{2,4}\s*년", match["right"]):
                continue
            section = paragraph.get("source_location", {}).get("section")
            if scopes[index] is None and not section:
                continue
            key = (scopes[index], section, recruitment_round(paragraphs, index), edges)
            year = re.match(r"(\d{4})\s*년", match["left"])
            short = re.match(r"['’‘](\d{2})\s*년", match["left"])
            if year:
                reference = extract_date_candidates(match[0], timezone_name="Asia/Seoul")
                if len(reference) == 1 and not reference[0].review_reasons:
                    explicit.setdefault(key, set()).add(int(year[1]))
            elif short:
                ranges.append((index, match.start(), key, int(short[1])))
    verified: dict[int, dict[int, int]] = {}
    for index, start, key, suffix in ranges:
        years = explicit.get(key, set())
        if len(years) == 1:
            year = next(iter(years))
            if year % 100 == suffix:
                verified.setdefault(index, {})[start] = year
    return verified


def _date_candidate_records(
    adapted: ExtractionInputAdapterResult,
    *,
    timezone_name: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """입력 단위 날짜를 원문 범위에 연결하고 원본 기준 중복만 제거한다."""
    records: list[dict[str, Any]] = []
    paragraphs = adapted.document_input["paragraphs"]
    verified_years = _verified_intake_years(paragraphs)
    for input_index, paragraph in enumerate(paragraphs):
        for rule_candidate in extract_date_candidates(
            paragraph["text"],
            timezone_name=timezone_name,
            verified_years=verified_years.get(input_index),
        ):
            recovery = _recover_input_selection(
                adapted,
                input_index,
                rule_candidate.start,
                rule_candidate.end,
            )
            review_reasons = list(
                dict.fromkeys(
                    rule_candidate.review_reasons
                    + list(recovery.get("review_reasons", []))
                )
            )
            review_note = _append_review_note(
                rule_candidate.note,
                recovery.get("review_note"),
            )
            candidate = {
                "input_index": input_index,
                "source_text": rule_candidate.source_text,
                "source_location": deepcopy(recovery["source_location"]),
                "normalized_value": deepcopy(rule_candidate.normalized_value),
                "review_required": bool(review_reasons),
                "review_reasons": review_reasons,
                "review_note": review_note or None,
            }
            records.append(
                {
                    "input_index": input_index,
                    "rule_candidate": rule_candidate,
                    "candidate": candidate,
                    "recovery": recovery,
                }
            )

    _mark_cross_paragraph_periods(records)

    unique: list[dict[str, Any]] = []
    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    for record in records:
        recovery = record["recovery"]
        raw_range = recovery["raw_range"]
        source_refs = tuple(
            ref for ref in recovery.get("source_refs", []) if isinstance(ref, str)
        ) or (f"element:{recovery['element_id']}",)
        normalized = json.dumps(
            record["candidate"]["normalized_value"],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        key = (
            source_refs,
            raw_range["start"],
            raw_range["end"],
            normalized,
        )
        occurrence = {
            "input_index": record["input_index"],
            "cleaned_range": {
                "start": record["rule_candidate"].start,
                "end": record["rule_candidate"].end,
            },
        }
        if key in seen:
            retained = seen[key]
            retained["occurrences"].append(occurrence)
            retained_candidate = retained["candidate"]
            duplicate_candidate = record["candidate"]
            retained_candidate["review_reasons"] = list(
                dict.fromkeys(
                    retained_candidate["review_reasons"]
                    + duplicate_candidate["review_reasons"]
                )
            )
            retained_candidate["review_required"] = bool(
                retained_candidate["review_reasons"]
            )
            retained_candidate["review_note"] = _append_review_note(
                retained_candidate["review_note"],
                duplicate_candidate["review_note"],
            ) or None
            continue
        record["occurrences"] = [occurrence]
        seen[key] = record
        unique.append(record)

    candidates: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    for number, record in enumerate(unique, start=1):
        candidate_id = f"C-{number:03d}"
        candidate = deepcopy(record["candidate"])
        candidate["input_indices"] = list(
            dict.fromkeys(
                occurrence["input_index"] for occurrence in record["occurrences"]
            )
        )
        candidate["candidate_id"] = candidate_id
        recovery = record["recovery"]
        rule_candidate: DateCandidate = record["rule_candidate"]
        candidates.append(candidate)
        traces.append(
            {
                "candidate_id": candidate_id,
                "input_index": record["input_index"],
                "cleaned_range": {
                    "start": rule_candidate.start,
                    "end": rule_candidate.end,
                },
                "input_occurrences": deepcopy(record["occurrences"]),
                "original_source_text": recovery["evidence_quote"],
                "raw_range": deepcopy(recovery["raw_range"]),
                "element_id": recovery["element_id"],
                "source_refs": deepcopy(recovery["source_refs"]),
                "source_fragments": deepcopy(recovery["source_fragments"]),
                "source_location": deepcopy(recovery["source_location"]),
                "normalized_value": deepcopy(candidate["normalized_value"]),
                "review_reasons": deepcopy(candidate["review_reasons"]),
                "review_note": candidate["review_note"],
            }
        )
    return candidates, traces


def _restore_text(
    adapted: ExtractionInputAdapterResult,
    source_location: dict[str, Any],
    value: str,
    *,
    input_index: int | None = None,
) -> dict[str, Any]:
    """검증된 입력 문단의 문자열을 원문으로 복원한다.

    입력 문단 번호가 없으면 기존 전체 위치 탐색을 수행한다.
    동일 문단 안에서 복수 원문 위치가 확인되면 복원을 거부한다.
    """
    paragraphs = adapted.document_input["paragraphs"]

    if input_index is not None:
        if type(input_index) is not int or not 0 <= input_index < len(paragraphs):
            raise SourceRestorationError(
                "유효하지 않은 입력 문단 번호입니다.",
            detail="invalid_input_paragraph_index",
            )

    recoveries: list[dict[str, Any]] = []

    for index, paragraph in enumerate(paragraphs):
        if input_index is not None and index != input_index:
            continue

        if paragraph.get("source_location") != source_location:
            continue

        for start, end in text_ranges(paragraph["text"], value):
            recoveries.append(_recover_input_selection(adapted, index, start, end))

    if not recoveries or any(recovery != recoveries[0] for recovery in recoveries[1:]):
        raise SourceRestorationError(
            "정제 인용을 하나의 원문 인용과 위치로 확정할 수 없습니다.",
            detail="ambiguous_quote_location" if recoveries else "quote_location_not_found",
            candidate_count=len(recoveries),
        )

    return recoveries[0]

def add_display_location_hints(adapted: ExtractionInputAdapterResult, items) -> None:
    """Decorate verified response items after all source identity checks."""
    context = adapted._recovery_context
    if context is None:
        return
    document = context["document"]
    kind = document["file_type"]
    if kind not in {"pdf", "image"}:
        return
    surfaces = {surface["surface_id"]: surface for surface in document["surfaces"]
                if surface.get("display_orientation_verified") is True}
    if not surfaces:
        return
    supported_locators = {"pdf_text", "pdf_table"} if kind == "pdf" else {"image_region"}
    labels = ("상단", "중단", "하단")
    for item in items:
        location = item.get("source_location")
        quote = item.get("evidence_quote")
        if (not isinstance(location, dict) or location.get("locator_type") not in supported_locators
                or location.get("locator_text") is not None or not isinstance(quote, str) or not quote):
            continue
        try:
            recovered = _restore_text(adapted, location, quote)
        except SourceRestorationError:
            continue
        if recovered["evidence_quote"] != quote or recovered["source_location"] != location:
            continue
        fragments = recovered["source_fragments"]
        if len(fragments) != 1 or len(recovered["source_refs"]) != 1:
            continue
        position = fragments[0]["position"]
        surface = surfaces.get(position.get("surface_id"))
        region = position.get("region")
        if surface is None or not isinstance(region, dict):
            continue
        height = surface["height"]
        top = region["y"]
        bottom = top + region["height"]
        for index, label in enumerate(labels):
            if height * index / 3 <= top < bottom <= height * (index + 1) / 3:
                prefix = "페이지" if kind == "pdf" else "이미지"
                item["source_location"] = {**location, "locator_text": f"{prefix} {label}"}
                break


def _restore_value_in_quote(
    adapted: ExtractionInputAdapterResult,
    quote_recovery: dict[str, Any],
    quote: str,
    value: str,
    *,
    input_index: int | None = None,
) -> dict[str, Any]:
    """검증된 인용 범위 안에서 유일한 값만 원문 위치로 복원한다."""
    quote_range = quote_recovery.get("raw_range")
    quote_fragments = quote_recovery.get("source_fragments")
    if (
        not isinstance(quote_range, dict)
        or type(quote_range.get("start")) is not int
        or type(quote_range.get("end")) is not int
        or not isinstance(quote_fragments, list)
        or not quote_fragments
    ):
        raise SourceRestorationError("검증된 인용의 원문 범위와 source part를 확인할 수 없습니다.", detail="invalid_quote_source_range")

    def belongs_to_quote(recovery: dict[str, Any]) -> bool:
        value_range = recovery.get("raw_range")
        value_fragments = recovery.get("source_fragments")
        if (
            recovery.get("element_id") != quote_recovery.get("element_id")
            or not isinstance(value_range, dict)
            or type(value_range.get("start")) is not int
            or type(value_range.get("end")) is not int
            or not quote_range["start"] <= value_range["start"] < value_range["end"] <= quote_range["end"]
            or not isinstance(value_fragments, list)
            or not value_fragments
        ):
            return False

        quote_parts = {fragment.get("span_index"): fragment for fragment in quote_fragments}
        for fragment in value_fragments:
            quote_part = quote_parts.get(fragment.get("span_index"))
            part_range = fragment.get("text_range")
            quote_part_range = quote_part.get("text_range") if quote_part else None
            if (
                not isinstance(part_range, dict)
                or not isinstance(quote_part_range, dict)
                or fragment.get("position") != quote_part.get("position")
                or type(part_range.get("start")) is not int
                or type(part_range.get("end")) is not int
                or not quote_part_range["start"] <= part_range["start"] < part_range["end"] <= quote_part_range["end"]
            ):
                return False
        return True
    value_ranges = list(text_ranges(quote, value))
    if len(value_ranges) != 1:
        raise SourceRestorationError(
            "근거 인용 안에서 값을 하나의 원문 위치로 확정할 수 없습니다.",
            detail="ambiguous_value_location" if value_ranges else "value_not_uniquely_mapped",
            candidate_count=len(value_ranges),
        )
    value_start, value_end = value_ranges[0]
    candidates: list[dict[str, Any]] = []

    for index, paragraph in enumerate(adapted.document_input["paragraphs"]):
        if input_index is not None and index != input_index:
            continue

        if paragraph.get("source_location") != quote_recovery.get("source_location"):
            continue

        for quote_start, _ in text_ranges(paragraph["text"], quote):
            recovered = _recover_input_selection(
                adapted, index, quote_start + value_start, quote_start + value_end,
            )
            if belongs_to_quote(recovered):
                candidates.append(recovered)
    if not candidates:
        raise SourceRestorationError(
            "근거 인용 안에서 값을 하나의 원문 위치로 확정할 수 없습니다.",
            detail="value_not_uniquely_mapped",
            candidate_count=0,
        )
    first = candidates[0]
    if any(candidate != first for candidate in candidates[1:]):
        raise SourceRestorationError(
            "근거 인용 안에서 값의 원문 위치가 모호합니다.",
            detail="ambiguous_value_location",
            candidate_count=len(candidates),
        )
    return first


def restore_extraction_sources(
    result: dict[str, Any],
    adapted: ExtractionInputAdapterResult,
    *,
    source_trace: dict[str, int] | None = None,
    evidence_trace: dict[str, EvidenceDiagnostic] | None = None,
) -> dict[str, Any]:
    """정규화 결과의 정제 인용·값·위치를 보존 원문 기준으로 복원한다.

    입력 객체는 변경하지 않는다. 복원할 수 없는 인용이나 복수 위치는 검토 표시를
    붙인 성공값으로 만들지 않고 ``SourceRestorationError``로 거부한다.
    """
    from ai.schedule_context import resolve_item_paragraph_index

    if adapted.status != "ready" or adapted.document_input.get("document_complete") is not True:
        raise SourceRestorationError("완전한 추출 입력만 결과 원문 복원에 사용할 수 있습니다.")

    if not isinstance(result, dict) or not isinstance(result.get("fields"), dict):
        raise SourceRestorationError("복원할 추출 fields 객체가 필요합니다.")

    restored = deepcopy(result)

    for field_name, items in restored["fields"].items():
        if not isinstance(items, list):
            raise SourceRestorationError("추출 필드는 항목 배열이어야 합니다.")

        for item_index, item in enumerate(items):
            if item.get("item_status") in {
                "not_found", "not_applicable", "unverified",
            }:
                continue

            quote = item.get("evidence_quote")
            location = item.get("source_location")

            prior = (evidence_trace or {}).get(item.get("item_id"))
            index = None
            try:
                if not isinstance(quote, str) or not quote or not isinstance(location, dict):
                    raise SourceRestorationError("근거 인용과 입력 원문 위치가 필요합니다.", detail="missing_quote_or_location")

                # 내부 문단 추적 정보 검증

                if source_trace is not None:
                    index = resolve_item_paragraph_index(
                        item,
                        adapted.document_input["paragraphs"],
                        source_trace,
                    )

                    if index is None:
                        raise SourceRestorationError(
                            "입력 문단 추적 정보를 검증할 수 없습니다.",
                            detail="invalid_paragraph_trace",
                        )

                evidence = _restore_text(
                    adapted,
                    location,
                    quote,
                    input_index=index,
                )
                item["evidence_quote"] = evidence["evidence_quote"]
                item["source_location"] = evidence["source_location"]

                source_value = item.get("source_value")

                if isinstance(source_value, str) and source_value:
                    value_recovery = _restore_value_in_quote(
                        adapted,
                        evidence,
                        quote,
                        source_value,
                        input_index=index,
                    )
                    item["source_value"] = value_recovery["evidence_quote"]

                review = _merge_review(item, evidence)
                item.update(review)
            except SourceRestorationError as exc:
                diagnostic = exc.diagnostic
                traced_index = prior.input_paragraph_index if prior else index
                paragraph = (adapted.document_input["paragraphs"][traced_index]
                             if type(traced_index) is int else None)
                exc.diagnostic = replace(
                    diagnostic,
                    field=field_name,
                    item_index=prior.item_index if prior else item_index,
                    input_paragraph_index=traced_index,
                    quote_length=prior.quote_length if prior else len(quote) if isinstance(quote, str) else None,
                    paragraph_length=len(paragraph["text"]) if paragraph else None,
                    normalization_applied=prior.normalization_applied if prior else None,
                    candidate_count=(diagnostic.candidate_count if diagnostic.candidate_count is not None
                                     else prior.candidate_count if prior else None),
                )
                raise

    return restored


def collect_verified_review_sources(
    result: dict[str, Any],
    adapted: ExtractionInputAdapterResult,
) -> dict[str, list[dict[str, Any]]]:
    """복원된 결과에 연결된 상충 근거의 추가 원문 근거를 반환한다.

    반환값은 결과 봉투를 만들 때만 사용되는 내부 입력이다. 입력 문단과 원문
    위치 양쪽에서 복원 가능한 native/OCR 및 날짜 후보만 보존하며, 자동으로
    어느 한 후보를 우선하지 않는다. 복원되지 않은 경고 문자열은 외부 근거로
    승격하지 않는다.
    """
    context = adapted._recovery_context
    if (
        adapted.status != "ready"
        or not isinstance(context, dict)
        or not isinstance(result, dict)
        or not isinstance(result.get("fields"), dict)
    ):
        raise SourceRestorationError("검토 근거에는 준비된 원문 복원 컨텍스트가 필요합니다.")
    source_sets = context.get("verified_warning_sources")
    if not isinstance(source_sets, list):
        return {}

    candidate_groups: list[list[dict[str, Any]]] = []
    for source_set in source_sets:
        if not isinstance(source_set, list):
            continue
        group: list[dict[str, Any]] = []
        for source in source_set:
            if not isinstance(source, dict):
                continue
            index = source.get("paragraph_index")
            text = source.get("source_text")
            if type(index) is not int or not isinstance(text, str) or not text:
                continue
            paragraph = adapted.document_input["paragraphs"][index]
            start = paragraph["text"].find(text)
            if start < 0:
                continue
            try:
                recovered = _recover_input_selection(adapted, index, start, start + len(text))
            except SourceRestorationError:
                continue
            group.append(
                {
                    "role": "conflicting",
                    "source_value": recovered["evidence_quote"],
                    "evidence_quote": recovered["evidence_quote"],
                    "source_location": recovered["source_location"],
                }
            )
        if group:
            candidate_groups.append(group)

    # 날짜 conflict는 OCR 경고가 아니라 파서 날짜 후보의 같은 제출 의무 내
    # 상충으로 확정된다. 이 후보들도 원문으로 복원해 복수 근거에 포함한다.
    date_sources: list[dict[str, Any]] = []
    for candidate in adapted.document_input.get("date_candidates", []):
        if not isinstance(candidate, dict):
            continue
        normalized = candidate.get("normalized_value")
        source_text = candidate.get("source_text")
        index = candidate.get("input_index")
        if (
            not isinstance(normalized, dict)
            or not isinstance(source_text, str)
            or type(index) is not int
            or not 0 <= index < len(adapted.document_input["paragraphs"])
        ):
            continue
        value = normalized.get("start_iso") or normalized.get("end_iso")
        if not isinstance(value, str):
            continue
        try:
            recovered = _restore_text(
                adapted,
                adapted.document_input["paragraphs"][index]["source_location"],
                source_text,
            )
        except SourceRestorationError:
            continue
        date_sources.append(
            {
                "canonical_value": canonical_iso(value),
                "paragraph_index": index,
                "source": {
                    "role": "conflicting",
                    "source_value": recovered["evidence_quote"],
                    "evidence_quote": recovered["evidence_quote"],
                    "source_location": recovered["source_location"],
                },
            }
        )

    by_item: dict[str, list[dict[str, Any]]] = {}
    for items in result["fields"].values():
        if not isinstance(items, list):
            continue
        for item in items:
            if (
                not isinstance(item, dict)
                or "conflicting_source" not in item.get("review_reasons", [])
                or not isinstance(item.get("item_id"), str)
                or not isinstance(item.get("source_location"), dict)
            ):
                continue
            matched = [
                deepcopy(source)
                for group in candidate_groups
                if any(source["source_location"] == item["source_location"] for source in group)
                for source in group
            ]
            normalized = item.get("normalized_value")
            date_value = (
                normalized.get("due_date")
                if isinstance(normalized, dict) and isinstance(normalized.get("due_date"), dict)
                else normalized
            )
            conflict_values = (
                date_value.get("conflict_values")
                if isinstance(date_value, dict) and date_value.get("date_type") == "conflict"
                else None
            )
            item_index = input_paragraph_index(
                adapted.document_input["paragraphs"],
                item["source_location"],
                item.get("evidence_quote"),
            )
            if isinstance(conflict_values, list) and type(item_index) is int:
                wanted = {
                    canonical_iso(value)
                    for value in conflict_values
                    if isinstance(value, str)
                }
                item_key = obligation_key(
                    adapted.document_input["paragraphs"],
                    item_index,
                    item.get("evidence_quote"),
                )
                if item_key is not None:
                    matched.extend(
                        deepcopy(entry["source"])
                        for entry in date_sources
                        if entry["canonical_value"] in wanted
                        and obligation_key(
                            adapted.document_input["paragraphs"],
                            entry["paragraph_index"],
                            entry["source"]["evidence_quote"],
                        ) == item_key
                    )
            if not matched:
                continue
            primary_key = (item.get("evidence_quote"), item.get("source_location"))
            unique: list[dict[str, Any]] = []
            seen: set[tuple[Any, ...]] = set()
            for source in matched:
                key = (
                    source.get("evidence_quote"),
                    repr(source.get("source_location")),
                )
                if (
                    key in seen
                    or key == (primary_key[0], repr(primary_key[1]))
                    or (
                        source.get("source_location") == primary_key[1]
                        and isinstance(source.get("evidence_quote"), str)
                        and isinstance(primary_key[0], str)
                        and (
                            source["evidence_quote"] in primary_key[0]
                            or primary_key[0] in source["evidence_quote"]
                        )
                    )
                ):
                    continue
                seen.add(key)
                unique.append(source)
            by_item[item["item_id"]] = unique
    return by_item


def adapt_extraction_input(
    document: dict[str, Any],
    *,
    document_id: str,
    config: ExtractionInputConfig,
    timing_observer: Callable[[str, float], None] | None = None,
) -> ExtractionInputAdapterResult:
    """공통 문서를 추출 입력으로 변환하고 불완전 입력은 fail-closed 처리한다."""
    _validate_config(config)
    mode = config.preprocessing_mode
    if not isinstance(document_id, str) or not document_id.strip():
        raise ValueError("실행 범위의 document_id가 필요합니다.")
    if config.deadline_exceeded:
        return _failure_result(InputFailureKind.TIMEOUT, mode, ["deadline_exceeded"])
    if not isinstance(document, dict):
        return _failure_result(InputFailureKind.PARSING, mode, ["invalid_document"])
    if document.get("status") == "failure":
        kind = _parser_failure_kind(document)
        return _failure_result(kind, mode, [f"upstream_{kind.value}_failure"])
    if (
        document.get("document_structure_version") != "0.1.0"
        or document.get("file_type") not in {"pdf", "docx", "hwp", "image"}
        or not isinstance(document.get("elements"), list)
    ):
        return _failure_result(InputFailureKind.PARSING, mode, ["invalid_common_document"])
    if not any(
        isinstance(element.get("text"), str) and element["text"].strip()
        for element in document["elements"]
        if isinstance(element, dict)
    ):
        return _failure_result(InputFailureKind.PARSING, mode, ["no_analysis_text"])

    working = deepcopy(document)
    preparation_started = perf_counter()
    try:
        if mode == PreprocessingMode.ON:
            cleaned = clean_document(working, document_id=document_id)
            processed = chunk_document(
                cleaned,
                budget=config.budget,
                measure=config.measure,
                template=deepcopy(config.template),
                annotations=deepcopy(config.annotations),
                contexts=deepcopy(config.contexts),
            )
            paragraphs, paragraph_sources, reasons = _chunk_paragraphs(processed)
            deferred = processed["chunking"]["deferred"]
            if deferred:
                reasons.extend(
                    f"deferred:{entry.get('reason', 'unknown')}" for entry in deferred
                )
            if not processed["chunking"]["ready_for_model"]:
                reasons.append("not_ready_for_model")
        else:
            paragraphs, paragraph_sources, reasons = _raw_paragraphs(working)
    except (AttributeError, KeyError, TypeError, ValueError):
        if timing_observer is not None:
            timing_observer("preprocessing", perf_counter() - preparation_started)
        return _failure_result(
            InputFailureKind.PREPROCESSING,
            mode,
            ["input_adapter_error"],
        )

    if timing_observer is not None:
        timing_observer("preprocessing", perf_counter() - preparation_started)

    document_input = {
        "document_complete": not reasons and bool(paragraphs),
        "paragraphs": paragraphs,
        "date_candidates": [],
    }
    if not paragraphs:
        reasons.append("no_analysis_text")
    ocr_warnings = _link_ocr_warnings(working, paragraph_sources)
    verified_warning_sources = _verified_numeric_warning_sources(
        working,
        paragraph_sources,
        paragraphs,
    )
    _attach_verified_warning_counts(ocr_warnings, verified_warning_sources)
    document_input["coverage"] = _coverage_from_warnings(ocr_warnings)
    if reasons:
        failure_kind = (
            InputFailureKind.PARSING
            if mode == PreprocessingMode.OFF and reasons == ["no_analysis_text"]
            else InputFailureKind.PREPROCESSING
        )
        return _failure_result(
            failure_kind,
            mode,
            reasons,
            document_input=document_input,
            paragraph_sources=paragraph_sources,
            ocr_warnings=ocr_warnings,
        )

    if (
        document_input["coverage"]["status"] == "partial"
        and not config.partial_coverage_contract_enabled
    ):
        return _failure_result(
            InputFailureKind.OCR,
            mode,
            ["partial_ocr_contract_not_enabled"],
            document_input=document_input,
            paragraph_sources=paragraph_sources,
            ocr_warnings=ocr_warnings,
        )

    adapted = ExtractionInputAdapterResult(
        status="ready",
        document_input=document_input,
        failure=None,
        trace={
            "adapter_version": "0.1.0",
            "preprocessing_mode": mode.value,
            "not_found_allowed": document_input["coverage"]["status"] == "complete",
            "incompleteness_reasons": [],
            "paragraph_sources": paragraph_sources,
            "ocr_warnings": ocr_warnings,
        },
        _recovery_context={
            "document": working,
            "processed": processed if mode == PreprocessingMode.ON else None,
            "verified_warning_sources": verified_warning_sources,
        },
    )
    rules_started = perf_counter()
    try:
        date_candidates, candidate_sources = _date_candidate_records(
            adapted,
            timezone_name=config.timezone_name,
        )
    except (KeyError, SourceRestorationError, TypeError, ValueError):
        if timing_observer is not None:
            timing_observer("rules", perf_counter() - rules_started)
        return _failure_result(
            InputFailureKind.PREPROCESSING,
            mode,
            ["date_candidate_mapping_failed"],
            document_input=document_input,
            paragraph_sources=paragraph_sources,
            ocr_warnings=ocr_warnings,
        )
    if timing_observer is not None:
        timing_observer("rules", perf_counter() - rules_started)
    document_input["date_candidates"] = date_candidates
    adapted.trace["candidate_sources"] = candidate_sources
    return adapted
