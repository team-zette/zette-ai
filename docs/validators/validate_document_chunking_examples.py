#!/usr/bin/env python3
"""합성 분할 계획·직렬화·원문 복원을 확인한다. 운영 분할기는 아니다."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from validate_common_document_examples import is_integer, load_documents, require
from validate_text_cleaning_examples import (
    recover_source,
    unavailable,
    validate_view,
)


EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "examples" / "document_chunking_examples.json"
REQUIRED_CASE_IDS = {
    "pdf_page_spanning", "docx_sentences", "docx_merged_table",
    "oversized_unknown_order", "unicode_atomic",
}


def ancestor_ids(key: str, elements: dict[str, Any]) -> list[str]:
    """공통 문서 구조에서 검증한 요소 자신과 조상 ID를 반환한다."""
    result = []
    while key is not None:
        result.append(key)
        key = elements[key]["parent_id"]
    return result


def table_cell(key: str, table_id: str, elements: dict[str, Any]) -> dict[str, Any] | None:
    """해당 표에 직접 속하는 셀 조상을 찾는다."""
    for ancestor in ancestor_ids(key, elements):
        element = elements[ancestor]
        if element["kind"] == "cell" and element["parent_id"] == table_id:
            return element
    return None


def range_pair(bounds: dict[str, int], limit: int, allow_empty: bool = False) -> tuple[int, int]:
    """코드 포인트 반열린 범위를 검증한다."""
    start, end = bounds["start"], bounds["end"]
    require(is_integer(start) and is_integer(end), "범위 정수")
    require(0 <= start <= end <= limit and (allow_empty or start < end), "문자·행 범위")
    return start, end


def validate_boundaries(annotation: dict[str, Any], view: dict[str, Any]) -> set[int]:
    """확인한 합성 경계가 보호 구간·정제 변환 단위를 자르지 않는지 확인한다."""
    text = view["output"]["cleaned_text"]
    offsets = annotation["offsets"]
    require(offsets == sorted(set(offsets)) and offsets[0] == 0 and offsets[-1] == len(text), "분할 경계 목록")
    require(all(is_integer(value) and value <= len(text) for value in offsets), "분할 경계 인덱스")
    require(annotation["basis"] in {"whole_element", "fixture_sentence_annotations"}, "경계 근거")
    if annotation["basis"] == "whole_element":
        require(offsets == ([0, len(text)] if text else [0]), "요소 내부 임의 분할")
    else:
        for offset in offsets[1:-1]:
            require(text[:offset].rstrip().endswith((".", "!", "?", "。")), "합성 문장 끝 주석")
    protected = []
    for bounds in annotation["protected_ranges"]:
        protected.append(range_pair(bounds, len(text)))
        require(bool(bounds["reason"]), "보호 구간 이유")
    protected.extend(
        (segment["cleaned_range"]["start"], segment["cleaned_range"]["end"])
        for segment in view["output"]["segments"] if segment["operation"] == "replace"
    )
    require(not any(start < value < end for start, end in protected for value in offsets), "보호·NFC 변환 내부 경계")
    return set(offsets)


def validate_table(
    chunk: dict[str, Any], source: dict[str, Any], views: dict[str, Any],
    elements: dict[str, Any],
) -> set[str]:
    """표 행 경계·병합 셀·머리말과 해당 행의 빈 셀 참조를 확인한다."""
    table = chunk["table_slice"]
    body = [part for part in chunk["parts"] if part["role"] == "body"]
    table_body = [
        part for part in body if any(
            elements[key]["kind"] == "table"
            for key in ancestor_ids(views[part["view_id"]]["source"]["element_id"], elements)
        )
    ]
    if table is None:
        require(not table_body, "표 문맥·행 범위 누락")
        return set()
    key = table["table_id"]
    require(key in elements and elements[key]["kind"] == "table", "원본 표 참조")
    cells = [element for element in elements.values() if element["kind"] == "cell" and element["parent_id"] == key]
    require(bool(cells), "표 셀 누락")
    related = {
        view_id: table_cell(views[view_id]["source"]["element_id"], key, elements)
        for view_id in source["view_ids"]
    }
    related = {view_id: cell for view_id, cell in related.items() if cell is not None}
    headers = [header for header in source["table_headers"] if header["table_id"] == key]
    header_views = [view_id for header in headers for view_id in header["view_ids"]]
    refs = {key}
    if table["row_range"] is None:
        require(not table["header_context_view_ids"], "미확인 격자의 행 머리말 추정")
        required = {view_id for view_id in related if views[view_id]["output"]["cleaned_text"]}
        refs.update(cell["element_id"] for cell in cells)
    else:
        require(all(cell["grid"] is not None for cell in cells), "격자 없는 표의 행 분할")
        count = max(cell["grid"]["row"] + cell["grid"]["row_span"] for cell in cells)
        start, end = range_pair(table["row_range"], count)
        for cell in cells:
            grid = cell["grid"]
            require(not (grid["row"] < start < grid["row"] + grid["row_span"]), "병합 셀 시작 경계")
            require(not (grid["row"] < end < grid["row"] + grid["row_span"]), "병합 셀 끝 경계")
            if start <= grid["row"] < end and cell["text"] == "":
                refs.add(cell["element_id"])
        required = {
            view_id for view_id, cell in related.items()
            if start <= cell["grid"]["row"] < end and views[view_id]["output"]["cleaned_text"]
        }
        context = header_views if headers and start >= max(header["row_range"]["end"] for header in headers) else []
        require(table["header_context_view_ids"] == context, "표 머리말 재참조 누락")
    present = {part["view_id"] for part in table_body}
    require(present == required, "표 행의 셀·내부 문단 누락 또는 다른 행 혼입")
    for part in table_body:
        require(part["view_range"] == {"start": 0, "end": len(views[part["view_id"]]["output"]["cleaned_text"])}, "셀 내부 분할")
    actual_headers = [part["view_id"] for part in chunk["parts"] if part["role"] == "context" and part["view_id"] in header_views]
    require(actual_headers == table["header_context_view_ids"], "표 머리말 part 불일치")
    return refs


def recover_chunk(
    chunk: dict[str, Any], bounds: dict[str, int], views: dict[str, Any], elements: dict[str, Any],
) -> dict[str, Any]:
    """한 청크 part의 범위를 정제 뷰의 매핑을 통해 원문으로 되돌린다."""
    start, end = bounds["start"], bounds["end"]
    if not (is_integer(start) and is_integer(end) and start < end <= len(chunk["text"])):
        return {**unavailable("invalid_selection"), "source": None, "role": None}
    parts = [part for part in chunk["parts"] if max(start, part["chunk_range"]["start"]) < min(end, part["chunk_range"]["end"])]
    if any(part["role"] == "synthetic" for part in parts):
        return {**unavailable("synthetic_content"), "source": None, "role": None}
    if len(parts) != 1:
        return {**unavailable("multiple_parts"), "source": None, "role": None}
    part = parts[0]
    view = views[part["view_id"]]
    offset = part["view_range"]["start"] - part["chunk_range"]["start"]
    recovered = recover_source(view, elements[view["source"]["element_id"]], {"start": start + offset, "end": end + offset})
    return {**recovered, "source": view["source"], "role": part["role"]}


def validate_case(case: dict[str, Any], documents: dict[str, Any], views: dict[str, Any]) -> int:
    """한 분할 전후 사례에서 전체 범위 보존과 원문 복원을 확인한다."""
    source, output = case["input"], case["output"]
    document = documents[source["document_id"]]
    elements = {element["element_id"]: element for element in document["elements"]}
    require(output["retained_element_ids"] == list(elements), "원문 구조·빈 셀 보존")
    expected_views = [key for key, view in views.items() if view["source"]["document_id"] == source["document_id"]]
    require(source["view_ids"] == expected_views, "정제 뷰 누락·중복·순서")
    annotations = {item["view_id"]: item for item in source["boundaries"]}
    require(len(annotations) == len(source["boundaries"]) and set(annotations) == set(expected_views), "경계 주석 누락·중복")
    allowed = {key: validate_boundaries(annotations[key], views[key]) for key in expected_views}
    header_views = set()
    for header in source["table_headers"]:
        require(header["table_id"] in elements and elements[header["table_id"]]["kind"] == "table", "머리말 표 참조")
        for key in header["view_ids"]:
            require(key in expected_views, "머리말 뷰 참조")
            cell = table_cell(views[key]["source"]["element_id"], header["table_id"], elements)
            require(cell is not None and cell["grid"] is not None, "머리말 격자")
            start, end = header["row_range"]["start"], header["row_range"]["end"]
            require(is_integer(start) and is_integer(end) and start < end, "머리말 행 범위")
            require(start <= cell["grid"]["row"] and cell["grid"]["row"] + cell["grid"]["row_span"] <= end, "머리말 셀 범위")
            header_views.add(key)
    require(len(source["context_allowlist"]) == len(set(source["context_allowlist"])), "문맥 허용 목록 중복")
    for key in source["context_allowlist"]:
        require(key in expected_views, "다른 문서 문맥")
        require(elements[views[key]["source"]["element_id"]]["kind"] == "heading" or key in header_views, "미확인 제목·표 머리말 추정")

    coverage: dict[str, list[tuple[int, int]]] = {key: [] for key in expected_views}
    chunks, body_order = {}, []
    for chunk in output["chunks"]:
        key = chunk["chunk_id"]
        require(bool(key) and key not in chunks, "청크 ID 중복")
        require(chunk["budget_status"] == "not_measured", "미계측 예산의 호출 준비 완료 위장")
        cursor, refs, body_count = 0, set(), 0
        require(bool(chunk["parts"]), "빈 청크")
        for part in chunk["parts"]:
            start, end = range_pair(part["chunk_range"], len(chunk["text"]))
            require(start == cursor and chunk["text"][start:end] == part["text"], "청크 구간·내용 누락·겹침")
            role = part["role"]
            require(role in {"body", "context", "synthetic"}, "청크 part 역할")
            if role == "synthetic":
                require(part["view_id"] is None and part["view_range"] is None, "합성 구간의 가짜 원문 연결")
            else:
                view_id = part["view_id"]
                require(view_id in expected_views, "다른 문서·미존재 뷰 참조")
                view = views[view_id]
                require(view["output"]["mapping_status"] == "complete", "매핑 유실 뷰 분할")
                a, b = range_pair(part["view_range"], len(view["output"]["cleaned_text"]))
                require(part["text"] == view["output"]["cleaned_text"][a:b], "정제 조각 내용 변경")
                refs.update(ancestor_ids(view["source"]["element_id"], elements))
                if role == "body":
                    require(a in allowed[view_id] and b in allowed[view_id], "확인되지 않은 본문 분할 경계")
                    coverage[view_id].append((a, b))
                    body_order.append((expected_views.index(view_id), a))
                    body_count += 1
                else:
                    require(view_id in source["context_allowlist"] and a == 0 and b == len(view["output"]["cleaned_text"]), "문맥 재참조 범위·허용 여부")
                    if view_id in header_views:
                        require(chunk["table_slice"] is not None and table_cell(view["source"]["element_id"], chunk["table_slice"]["table_id"], elements) is not None, "다른 표에 머리말 재사용")
            cursor = end
        require(body_count > 0 and cursor == len(chunk["text"]), "본문 없는 청크·전체 직렬화 누락")
        if document["order_status"] == "unknown":
            require(body_count == 1 and not any(part["role"] == "context" for part in chunk["parts"]), "미확인 읽기 순서의 문맥 결합")
        refs.update(validate_table(chunk, source, views, elements))
        require(chunk["structure_refs"] == [key for key in elements if key in refs], "청크 구조·빈 셀 참조 누락")
        chunks[key] = chunk
    require(body_order == sorted(body_order), "본문 읽기 순서 변경")
    for deferred in output["deferred"]:
        key = deferred["view_id"]
        require(key in expected_views, "보류 뷰 참조")
        start, end = range_pair(deferred["view_range"], len(views[key]["output"]["cleaned_text"]))
        require(start in allowed[key] and end in allowed[key], "보류 범위의 보호 경계")
        require(deferred["reason"] == "no_safe_boundary", "미정의 보류 사유")
        coverage[key].append((start, end))
    for key, intervals in coverage.items():
        cursor = 0
        for start, end in sorted(intervals):
            require(start == cursor, "본문 누락·중복 또는 context로 본문 대체")
            cursor = end
        require(cursor == len(views[key]["output"]["cleaned_text"]), "미처리 범위 누락")
    require(source["scenario"] in {"boundary_demonstration", "simulate_oversized_atomic_unit"}, "합성 시나리오")
    if source["scenario"] == "simulate_oversized_atomic_unit":
        require(not chunks and bool(output["deferred"]), "큰 원자 단위의 임의 절단·전송")
    else:
        require(bool(chunks) and not output["deferred"], "정상 분할 예시 누락")
    require(isinstance(case["probes"], list) and bool(case["probes"]), "분할 후 복원 질의 누락")
    mapped_body = deferred_probe = False
    for probe in case["probes"]:
        if probe["chunk_id"] is None:
            require(probe["chunk_range"] is None and len(output["deferred"]) == 1, "보류 질의")
            expected = {"status": "deferred", **{key: output["deferred"][0][key] for key in ("view_id", "view_range")}}
        else:
            require(probe["chunk_id"] in chunks, "복원 청크 참조")
            expected = recover_chunk(chunks[probe["chunk_id"]], probe["chunk_range"], views, elements)
        require(probe["expected"] == expected, f"청크→원문 복원 불일치: {case['case_id']}")
        mapped_body = mapped_body or (expected["status"] == "mapped" and expected["role"] == "body")
        deferred_probe = deferred_probe or expected["status"] == "deferred"
    if source["scenario"] == "simulate_oversized_atomic_unit":
        require(deferred_probe, "보류 범위 확인 질의 누락")
    else:
        require(mapped_body, "성공 사례의 본문 원문 복원 질의 누락")
    return len(case["probes"])


def validate_examples(data: dict[str, Any], documents: dict[str, Any]) -> tuple[int, int]:
    """원문과 정제 뷰를 확인한 뒤 필수 분할 전후 사례를 검증한다."""
    require(data["fixture_kind"] == "synthetic_document_chunking", "합성 분할 표시")
    require(data["chunking_schema_version"] == data["cleaning_rules_version"] == data["mapping_version"] == "0.1.0", "분할·매핑 버전")
    require(data["parameters"] == dict.fromkeys(("target_input_tokens", "overlap_unit", "overlap_size", "token_counter", "gemini_model_id")), "미결 분할 수치의 임의 확정")
    views, references = {}, set()
    for view in data["views"]:
        key, source = view["view_id"], view["source"]
        require(bool(key) and key not in views, "정제 뷰 ID 중복")
        require(source["document_id"] in documents, "정제 문서 참조")
        element = next((element for element in documents[source["document_id"]]["elements"] if element["element_id"] == source["element_id"]), None)
        require(element is not None, "정제 요소 참조")
        validate_view(view, element)
        reference = (source["document_id"], source["element_id"])
        require(reference not in references, "같은 원문 요소의 뷰 중복")
        references.add(reference)
        views[key] = view
    expected_refs = {(doc_id, element["element_id"]) for doc_id, document in documents.items() for element in document["elements"] if element["text"] is not None}
    require(references == expected_refs, "원문 문자열·빈 셀 뷰 누락")
    keys = [case["case_id"] for case in data["cases"]]
    require(len(keys) == len(set(keys)) and REQUIRED_CASE_IDS <= set(keys), "필수 분할 사례 누락·중복")
    probes = sum(validate_case(case, documents, views) for case in data["cases"])
    return sum(len(case["output"]["chunks"]) for case in data["cases"]), probes


def run_negative_checks(data: dict[str, Any], documents: dict[str, Any]) -> int:
    """분할로 생길 수 있는 누락·위치 위장·경계 훼손을 거부하는지 확인한다."""
    mutations = [
        ("pdf_page_spanning", ("probes",), []),
        (None, ("cases",), [case for case in data["cases"] if case["case_id"] != "unicode_atomic"]),
        ("pdf_page_spanning", ("output", "chunks", 1, "parts", 0, "role"), "body"),
        ("docx_sentences", ("output", "retained_element_ids"), ["e1", "e2", "e4", "e5", "e6", "e7"]),
        ("docx_sentences", ("output", "chunks", 2, "structure_refs"), ["e1", "e3", "e4", "e5", "e6"]),
        ("pdf_page_spanning", ("output", "chunks", 0, "parts", 1, "view_id"), "pdf:e1"),
        ("docx_sentences", ("probes", 1, "expected", "raw_range", "start"), 0),
        ("pdf_page_spanning", ("probes", 0, "expected", "location_status"), "single"),
        ("pdf_page_spanning", ("probes", 1, "expected", "status"), "mapped"),
        ("docx_merged_table", ("output", "chunks", 1, "table_slice", "row_range", "end"), 2),
        ("docx_merged_table", ("output", "chunks", 2, "table_slice", "header_context_view_ids"), []),
        ("docx_sentences", ("input", "boundaries", 1, "offsets"), [0, 4, 26]),
        ("unicode_atomic", ("input", "boundaries", 0, "offsets"), [0, 1, 3]),
        ("oversized_unknown_order", ("output", "deferred"), []),
        ("docx_sentences", ("input", "context_allowlist"), ["docx:e1", "docx:e4", "docx:e2"]),
        (None, ("parameters", "target_input_tokens"), 2048),
    ]
    protected = next(case for case in data["cases"] if case["case_id"] == "docx_merged_table")
    view = next(view for view in data["views"] if view["view_id"] == "merged:e2")
    text = view["output"]["cleaned_text"]
    candidate = copy.deepcopy(protected)
    candidate["input"]["boundaries"][1]["basis"] = "fixture_sentence_annotations"
    candidate["input"]["boundaries"][1]["offsets"] = [0, text.index(".") + 1, len(text)]
    mutations.append((None, ("cases",), [candidate if case["case_id"] == candidate["case_id"] else case for case in data["cases"]]))
    merged_case = next(case for case in data["cases"] if case["case_id"] == "docx_merged_table")
    synthetic_only = [probe for probe in merged_case["probes"] if probe["expected"]["status"] == "synthetic_content"]
    mutations.append(("docx_merged_table", ("probes",), synthetic_only))
    for case_id, path, value in mutations:
        candidate = copy.deepcopy(data)
        target = candidate if case_id is None else next(case for case in candidate["cases"] if case["case_id"] == case_id)
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value
        try:
            validate_examples(candidate, documents)
        except ValueError:
            continue
        raise AssertionError(f"잘못된 분할·원문 연결 예시를 거부하지 못함: {case_id}")
    return len(mutations)


def main() -> None:
    """합성 분할 예시와 청크에서의 원문 복원 질의를 확인한다."""
    data = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))
    documents = load_documents(data)
    snapshot = copy.deepcopy((documents, data["views"]))
    chunks, probes = validate_examples(data, documents)
    require((documents, data["views"]) == snapshot, "공통 문서 원문·정제 뷰 변경")
    print(f"합성 분할 {len(data['cases'])}건, 청크 {chunks}개, 복원·보류 질의 {probes}건 검증 통과")
    count = run_negative_checks(data, documents)
    print(f"분할·원문 연결 오류 예시 {count}건 거부 확인")


if __name__ == "__main__":
    main()
