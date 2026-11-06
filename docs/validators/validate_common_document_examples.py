#!/usr/bin/env python3
"""공통 문서 fixture의 구조·원문 보존과 결과 위치 계약 호환성을 확인한다.

실제 파일 파서나 운영 전처리 검증기가 아닌 설계 예시 전용 검증이다.
정제·분할 검증기가 공유하는 구조 검사와 문서 fixture 로더를 제공한다.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError


PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_DIR = PROJECT_ROOT / "docs" / "examples" / "common_documents"
ANSWER_SCHEMA_PATH = (
    PROJECT_ROOT / "evaluation" / "schemas" / "answer_key.schema.json"
)
POSITION_KEYS = {
    "surface_id", "page", "section", "paragraph_index", "table_index", "cell",
    "region", "note",
}
KINDS = {"title": "heading", "text": "paragraph", "table": "table", "cell": "cell"}
PARENT_KINDS = {
    "heading": {None, "cell"}, "paragraph": {None, "cell"},
    "table": {None, "cell"}, "cell": {"table"},
}


def require(condition: bool, message: str) -> None:
    """위반 시 원문을 포함하지 않고 설계상의 불일치를 보고한다."""
    if not condition:
        raise ValueError(message)


def is_integer(value: Any, minimum: int = 0) -> bool:
    """bool을 제외하고 하한 이상의 정수인지 확인한다."""
    return type(value) is int and value >= minimum


def expected_location(
    output: dict[str, Any], element: dict[str, Any], span: dict[str, Any],
) -> dict[str, Any]:
    """단일 span 합성 예시에서 손실 없이 옮길 위치를 독립적으로 구성한다."""
    position = span["position"]
    surface = next(
        (item for item in output["surfaces"]
         if item["surface_id"] == position["surface_id"]),
        None,
    )
    file_type = output["file_type"]
    in_table = element["kind"] in {"table", "cell"}
    parent = element["parent_id"]
    by_id = {item["element_id"]: item for item in output["elements"]}
    while parent:
        in_table = in_table or by_id[parent]["kind"] in {"table", "cell"}
        parent = by_id[parent]["parent_id"]
    has_position = any(
        position[key] is not None
        for key in ("page", "section", "paragraph_index", "table_index", "cell")
    )
    if (file_type in {"pdf", "image"} and position["region"] is not None
            and surface is not None and surface["unit"] == "pixel"):
        locator_type = "image_region"
    elif file_type == "pdf" and position["page"] is not None:
        locator_type = "pdf_table" if in_table else "pdf_text"
    elif file_type == "docx" and has_position:
        locator_type = "docx_table_cell" if in_table else "docx_paragraph"
    elif file_type == "hwp" and has_position:
        locator_type = "hwp_section"
    else:
        locator_type = "document_scope"
    location = dict.fromkeys((
        "page", "section", "paragraph_index", "table_index", "cell",
        "image_region", "locator_text", "location_note",
    ))
    location["locator_type"] = locator_type
    notes = [position["note"]] if position["note"] else []
    if locator_type != "document_scope":
        for field in ("page", "section", "paragraph_index", "table_index", "cell"):
            location[field] = position[field]
        if locator_type == "image_region":
            location["image_region"] = {**position["region"], "unit": "pixel"}
        elif position["region"] is not None:
            notes.append("PDF point 영역은 결과 위치 계약에 옮기지 않고 내부 구조에 보존한다.")
        if any(position[k] is not None for k in ("paragraph_index", "table_index")):
            scope = {"pdf": "페이지 안", "docx": "문서 안", "hwp": "절 안"}[file_type]
            notes.append(f"문단·표 번호는 추출기 기준 0부터 시작하며, 번호 범위는 {scope}이다.")
    location["location_note"] = " ".join(notes) or None
    return location


def validate_case(data: dict[str, Any], locator_validator: Draft202012Validator) -> int:
    """한 합성 입출력 쌍과 부분 근거 투영의 불변 조건을 검증한다."""
    source, output = data["input"], data["output"]
    require(source["fixture_kind"] == "synthetic_parser_adapter_output", "합성 fixture 표시")
    require(output["document_structure_version"] == "0.1.0", "내부 버전")
    require(output["file_type"] in {"pdf", "docx", "hwp", "image"}, "파일 유형")
    require(output["order_status"] in {"reported", "unknown"}, "읽기 순서 상태")
    for key in ("file_type", "order_status", "surfaces"):
        require(source[key] == output[key], f"{key} 보존")

    surfaces: dict[str, Any] = {}
    for surface in output["surfaces"]:
        key = surface["surface_id"]
        require(bool(key) and key not in surfaces, "surface ID 중복")
        require(surface["kind"] in {"page", "image"}, "surface 종류")
        require(surface["unit"] in {"pixel", "point"}, "surface 좌표 단위")
        require(surface["width"] > 0 and surface["height"] > 0, "surface 크기")
        require(
            is_integer(surface["page"], 1) if surface["kind"] == "page"
            else surface["page"] is None,
            "surface 원본 페이지",
        )
        surfaces[key] = surface

    nodes = source["nodes"]
    elements = output["elements"]
    require(len(nodes) == len(elements), "구조 요소 누락·추가")
    source_ids = {node["ref"]: element["element_id"] for node, element in zip(nodes, elements)}
    require(len(source_ids) == len(nodes), "입력 참조 중복")
    seen: dict[str, Any] = {}
    grids: dict[str, set[tuple[int, int]]] = {}
    for node, element in zip(nodes, elements):
        key = element["element_id"]
        require(bool(key) and key not in seen, "요소 ID 중복")
        require(element["source_ref"] == node["ref"], "원본 노드 연결")
        require(element["kind"] == KINDS[node["type"]], "구조 종류 보존")
        parent = element["parent_id"]
        source_parent = node["parent_ref"]
        require(source_parent is None or source_parent in source_ids, "입력 부모 참조 누락")
        expected_parent = source_ids[source_parent] if source_parent is not None else None
        require(parent == expected_parent, "부모 참조 보존")
        require(parent is None or parent in seen, "부모 누락·순환·순서")
        parent_kind = seen[parent]["kind"] if parent else None
        require(parent_kind in PARENT_KINDS[element["kind"]], "부모 종류")
        if parent:
            require(seen[parent]["text"] is None, "부모·자식 텍스트 중복")
        for field in ("text", "heading_level", "grid"):
            require(element[field] == node[field], f"{field} 보존")
        level = element["heading_level"]
        require(level is None or (element["kind"] == "heading" and is_integer(level, 1)), "제목 계층")
        text = element["text"]
        require(text is None or isinstance(text, str), "원문 문자열")
        require(element["kind"] != "table" or text is None, "표 컨테이너")
        require(element["kind"] not in {"heading", "paragraph"} or text is not None, "제목·문단 원문")

        grid = element["grid"]
        if grid is not None:
            require(element["kind"] == "cell", "셀 이외 격자")
            require(all(is_integer(grid[k]) for k in ("row", "column")), "격자 인덱스")
            require(all(is_integer(grid[k], 1) for k in ("row_span", "column_span")), "병합 범위")
            occupied = {
                (row, column)
                for row in range(grid["row"], grid["row"] + grid["row_span"])
                for column in range(grid["column"], grid["column"] + grid["column_span"])
            }
            existing = grids.setdefault(parent, set())
            require(not existing.intersection(occupied), "병합 셀 중복·격자 겹침")
            existing.update(occupied)

        spans = element["source_spans"]
        require(len(spans) == len(node["positions"]), "위치 조각 누락")
        cursor = 0
        for raw, span in zip(node["positions"], spans):
            require(span["extraction_method"] in {"text", "ocr", "unknown"}, "추출 방식")
            require(span["extraction_method"] == raw["extraction_method"], "추출 방식 보존")
            position = span["position"]
            require(set(position) == POSITION_KEYS, "위치 속성 누락·추가")
            require(position == {k: raw[k] for k in POSITION_KEYS}, "위치 추정·손실")
            bounds = span["text_range"]
            if text is None:
                require(bounds is None and raw["start"] is None and raw["end"] is None, "컨테이너 문자 범위")
            else:
                require(bounds == {"start": raw["start"], "end": raw["end"]}, "문자 범위 보존")
                require(is_integer(bounds["start"]) and is_integer(bounds["end"]), "문자 인덱스")
                require(bounds["start"] == cursor and cursor <= bounds["end"] <= len(text), "문자 범위 누락·겹침")
                require(bounds["end"] > cursor or text == "", "빈 문자 조각")
                cursor = bounds["end"]
            for field in ("page", "paragraph_index", "table_index"):
                value = position[field]
                require(value is None or is_integer(value, 1 if field == "page" else 0), "원본 위치 번호")
            surface_id, region = position["surface_id"], position["region"]
            require(surface_id is None or surface_id in surfaces, "surface 참조 누락")
            if surface_id:
                require(position["page"] == surfaces[surface_id]["page"], "원본 페이지 불일치")
            if region is not None:
                require(surface_id is not None, "좌표계 없는 영역")
                surface = surfaces[surface_id]
                require(region["x"] >= 0 and region["y"] >= 0, "영역 원점")
                require(region["width"] > 0 and region["height"] > 0, "영역 크기")
                require(region["x"] + region["width"] <= surface["width"], "영역 가로 경계")
                require(region["y"] + region["height"] <= surface["height"], "영역 세로 경계")
            if all(position[k] is None for k in POSITION_KEYS - {"note", "surface_id"}):
                require(bool(position["note"]), "상세 위치 미확보 사유")
        if text is not None:
            require(bool(spans) and cursor == len(text), "원문 전체 범위 보존")
        seen[key] = element

    for projection in data["contract_projections"]:
        element = seen[projection["element_id"]]
        span = element["source_spans"][projection["span_index"]]
        bounds = span["text_range"]
        require(projection["evidence_quote"] == element["text"][bounds["start"]:bounds["end"]], "연속 원문 인용 보존")
        location = projection["source_location"]
        locator_validator.validate(location)
        position = span["position"]
        require(location == expected_location(output, element, span), "결과 위치 유형·정보·설명 보존")
        for field in ("page", "section", "paragraph_index", "table_index", "cell"):
            require(location[field] is None or location[field] == position[field], "결과 위치 추정")
        require(location["locator_text"] is None, "내부 ID의 위치 위장")
        if location["locator_type"] == "image_region":
            surface = surfaces[position["surface_id"]]
            require(surface["unit"] == "pixel", "확인되지 않은 좌표 단위 변환")
            require(location["image_region"] == {**position["region"], "unit": "pixel"}, "영역 투영")
        if location["locator_type"] == "document_scope":
            require(bool(location["location_note"]), "위치 미확보 설명")
            require(projection["review_required"] is True, "위치 미확보 검토 신호")
            require(projection["review_reasons"] == ["other"] and bool(projection["review_note"]), "위치 검토 사유")
        else:
            require(projection["review_required"] is False, "합성 투영 검토 상태")
            require(projection["review_reasons"] == [] and projection["review_note"] is None, "검토 사유 일관성")
    return len(data["contract_projections"])


def load_documents(data: dict[str, Any]) -> dict[str, Any]:
    """공개 합성 문서 fixture를 읽고 원문 구조를 검증한다."""
    schema = json.loads(ANSWER_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator({"$ref": "#/$defs/source_location", "$defs": schema["$defs"]})
    documents = {}
    for entry in data["documents"]:
        key = entry["document_id"]
        require(bool(key) and key not in documents, "문서 ID 중복")
        path, inline = entry["fixture_path"], entry["inline_fixture"]
        require((path is None) != (inline is None), "원문 fixture 참조")
        fixture = inline if inline is not None else json.loads((EXAMPLE_DIR.parent / path).read_text(encoding="utf-8"))
        validate_case(fixture, validator)
        documents[key] = fixture["output"]
    return documents


def run_negative_checks(
    cases: dict[str, Any], locator_validator: Draft202012Validator,
) -> int:
    """리뷰에서 재현한 위치 유실과 부모 참조 결함 등을 다시 확인한다."""
    candidates: list[tuple[str, dict[str, Any]]] = []

    invalid = copy.deepcopy(cases["pdf"])
    invalid["contract_projections"][0]["source_location"]["locator_type"] = "docx_paragraph"
    candidates.append(("PDF를 DOCX 위치로 오분류", invalid))

    invalid = copy.deepcopy(cases["pdf"])
    invalid["contract_projections"][0]["source_location"]["image_region"] = {
        "x": 0, "y": 0, "width": 1, "height": 1, "unit": "pixel",
    }
    candidates.append(("입력에 없는 결과 영역 생성", invalid))

    invalid = copy.deepcopy(cases["pdf"])
    location = invalid["contract_projections"][2]["source_location"]
    location["table_index"] = location["cell"] = None
    candidates.append(("확보한 표·셀 위치 삭제", invalid))

    invalid = copy.deepcopy(cases["docx"])
    invalid["contract_projections"][0]["source_location"]["location_note"] = None
    candidates.append(("추출기 번호 기준 설명 삭제", invalid))

    invalid = copy.deepcopy(cases["pdf"])
    invalid["input"]["nodes"][0]["parent_ref"] = "missing-parent"
    candidates.append(("입력 부모 참조 유실", invalid))

    invalid = copy.deepcopy(cases["unknown_location"])
    invalid["input"]["nodes"][0]["positions"][0]["end"] -= 1
    invalid["output"]["elements"][0]["source_spans"][0]["text_range"]["end"] -= 1
    candidates.append(("Unicode 마지막 문자 범위 누락", invalid))

    for label, candidate in candidates:
        try:
            validate_case(candidate, locator_validator)
        except (ValueError, ValidationError):
            continue
        raise AssertionError(f"오류 예시를 거부하지 못함: {label}")
    return len(candidates)


def main() -> None:
    """공개 합성 5건과 기존 위치 스키마의 호환성을 확인한다."""
    schema = json.loads(ANSWER_SCHEMA_PATH.read_text(encoding="utf-8"))
    locator_schema = {"$ref": "#/$defs/source_location", "$defs": schema["$defs"]}
    locator_validator = Draft202012Validator(locator_schema)
    paths = sorted(EXAMPLE_DIR.glob("*.json"))
    require({path.stem for path in paths} == {"pdf", "docx", "hwp", "image", "unknown_location"}, "합성 사례 구성")
    projections = 0
    cases = {}
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        require(data["case_id"] == path.stem, "사례 ID")
        cases[path.stem] = data
        projections += validate_case(data, locator_validator)
        print(f"PASS: {path.name}")
    print(f"합성 입출력 {len(paths)}건, 결과 위치 투영 {projections}건 검증 통과")
    negative_count = run_negative_checks(cases, locator_validator)
    print(f"리뷰 회귀·문자 범위 오류 예시 {negative_count}건 거부 확인")


if __name__ == "__main__":
    main()
