#!/usr/bin/env python3
"""합성 정제·원문 복원 예시를 확인한다. 운영 전처리 구현은 아니다.

분할 검증기가 공유하는 정제 뷰 검사와 원문 범위 복원을 제공한다.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import re
from typing import Any
import unicodedata

from validate_common_document_examples import (
    is_integer,
    load_documents,
    require,
)


EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples"
EXAMPLE_PATH = EXAMPLE_DIR / "text_cleaning_examples.json"
HORIZONTAL = re.compile(r"[ \t\u00a0]+")
SUSPECT_CHARACTERS = "\ufffd\x00\u200b\ufeff"
TRANSFORM_RULES = {
    "line_endings", "nfc", "horizontal_space", "trailing_space", "blank_lines",
}
ALL_RULES = TRANSFORM_RULES | {
    "line_wrap_preserve", "duplicate_preserve", "suspect_preserve",
}
REQUIRED_CASE_IDS = {
    "line_endings", "nfc_hangul", "nfc_expansion", "horizontal_space",
    "indentation", "trailing_space", "blank_lines", "combined",
    "suspect_characters", "line_wrap", "layout_preserve", "duplicate_a",
    "duplicate_b", "partial_location", "composed_line_rules", "whitespace_cell",
    "empty_cell", "cross_page", "unknown_location", "image_known",
    "image_unknown", "mapping_unavailable",
}


def reference_text(raw: str, mode: str) -> str:
    """합성 기대 문자열을 규칙 순서대로 확인하는 작은 참조 계산이다."""
    text = unicodedata.normalize("NFC", raw.replace("\r\n", "\n").replace("\r", "\n"))
    if mode == "preserve":
        return text
    lines = []
    for line in text.split("\n"):
        prefix = re.match(r"[ \t\u00a0]*", line).group()
        body = line[len(prefix):]
        line = prefix + HORIZONTAL.sub(" ", body)
        lines.append(re.sub(r"[ \t\u00a0]+$", "", line))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def transform_piece(
    raw: str, segment: dict[str, Any], mode: str,
) -> str:
    """원문 조각에 선언한 변환의 전제와 결과를 확인한다."""
    bounds = segment["source_range"]
    start, end = bounds["start"], bounds["end"]
    text = raw[start:end]
    order = ["line_endings", "nfc", "horizontal_space", "trailing_space", "blank_lines"]
    rules = segment["rules"]
    require(bool(rules) and set(rules) <= TRANSFORM_RULES, "변환 규칙 목록")
    require(rules == sorted(set(rules), key=order.index), "규칙 적용 순서·중복")
    for rule in rules:
        if rule == "line_endings":
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        elif rule == "nfc":
            text = unicodedata.normalize("NFC", text)
        else:
            require(mode == "prose", "미확인 정렬·양식의 공백 변환")
            if rule == "horizontal_space":
                require(HORIZONTAL.fullmatch(text) is not None, "가로 공백 이외 변환")
                line_start = max(raw.rfind("\n", 0, start), raw.rfind("\r", 0, start)) + 1
                require(bool(raw[line_start:start].strip(" \t\u00a0")), "앞 들여쓰기 축약")
                text = " "
            elif rule == "trailing_space":
                require(HORIZONTAL.fullmatch(text) is not None, "비공백 삭제")
                require(end == len(raw) or raw[end] in "\r\n", "줄 끝 이외 공백 삭제")
                text = ""
            elif rule == "blank_lines":
                require(re.fullmatch(r"\n{3,}", text) is not None, "빈 줄 이외 축약")
                text = "\n\n"
    return text


def validate_view(case: dict[str, Any], element: dict[str, Any]) -> None:
    """최초 원문을 덮는 매핑과 정제 규칙 준수 여부를 검증한다."""
    raw, view = element["text"], case["output"]
    require(isinstance(raw, str), "컨테이너에 정제 뷰 생성")
    mode = case["context"]["whitespace_mode"]
    require(mode in {"prose", "preserve"}, "공백 문맥")
    require(set(case["rule_ids"]) <= ALL_RULES, "미정의 규칙")
    require(isinstance(view["cleaned_text"], str), "정제 문자열")
    expected_issues = [
        {"code": "text_corruption_suspected", "source_range": {"start": i, "end": i + 1}}
        for i, character in enumerate(raw) if character in SUSPECT_CHARACTERS
    ]
    require(view["issues"] == expected_issues, "의심 문자 누락·범위 오류")
    if view["mapping_status"] == "unavailable":
        require(view["segments"] == [] and bool(view["mapping_note"]), "매핑 유실 사유·사용 금지")
        return
    require(view["mapping_status"] == "complete" and view["mapping_note"] is None, "매핑 상태")
    clean = view["cleaned_text"]
    require(clean == reference_text(raw, mode), "정제 규칙의 전체 적용 결과")
    source_cursor = cleaned_cursor = 0
    for segment in view["segments"]:
        source, target = segment["source_range"], segment["cleaned_range"]
        require(
            all(is_integer(bounds[key]) for bounds in (source, target) for key in ("start", "end")),
            "문자 범위 정수",
        )
        require(source["start"] == source_cursor and target["start"] == cleaned_cursor, "매핑 누락·겹침·순서")
        require(source_cursor < source["end"] <= len(raw), "원문 범위·원문 없는 삽입")
        require(cleaned_cursor <= target["end"] <= len(clean), "정제 범위")
        original, cleaned = raw[source_cursor:source["end"]], clean[cleaned_cursor:target["end"]]
        operation = segment["operation"]
        if operation == "copy":
            require(segment["rules"] == [] and original == cleaned, "copy 내용·길이")
        else:
            require(set(segment["rules"]) <= set(case["rule_ids"]), "사례 규칙과 변환 이력 불일치")
            require(transform_piece(raw, segment, mode) == cleaned, "변환 조각 내용")
            if operation == "delete":
                require(cleaned == "" and segment["rules"] == ["trailing_space"], "삭제 규칙")
            else:
                require(operation == "replace" and bool(cleaned) and original != cleaned, "replace 구간")
        source_cursor, cleaned_cursor = source["end"], target["end"]
    require(source_cursor == len(raw) and cleaned_cursor == len(clean), "문자열 전체 매핑")


def unavailable(status: str) -> dict[str, Any]:
    """원문 근거를 만들어내지 않는 복원 실패 표현을 반환한다."""
    return {
        "status": status, "mapping_precision": "unavailable", "raw_range": None,
        "evidence_quote": None, "source_fragments": [], "location_status": "unavailable",
    }


def recover_source(
    case: dict[str, Any], element: dict[str, Any], bounds: dict[str, int],
) -> dict[str, Any]:
    """검증된 합성 매핑의 정제 범위를 원문 연속 범위와 위치 조각으로 복원한다."""
    view = case["output"]
    if view["mapping_status"] != "complete":
        return unavailable("mapping_unavailable")
    start, end = bounds["start"], bounds["end"]
    if not (is_integer(start) and is_integer(end) and start < end <= len(view["cleaned_text"])):
        return unavailable("invalid_selection")
    selected: list[tuple[int, int]] = []
    precision = "exact"
    for segment in view["segments"]:
        source, target = segment["source_range"], segment["cleaned_range"]
        if segment["operation"] == "delete":
            if start < target["start"] < end:
                selected.append((source["start"], source["end"]))
            continue
        left, right = max(start, target["start"]), min(end, target["end"])
        if left >= right:
            continue
        if segment["operation"] == "copy":
            selected.append((source["start"] + left - target["start"], source["start"] + right - target["start"]))
        else:
            selected.append((source["start"], source["end"]))
            if left != target["start"] or right != target["end"]:
                precision = "expanded"
    require(bool(selected), "선택 구간의 원문 없음")
    raw_start, raw_end = min(item[0] for item in selected), max(item[1] for item in selected)
    fragments, known = [], []
    for index, span in enumerate(element["source_spans"]):
        source = span["text_range"]
        left, right = max(raw_start, source["start"]), min(raw_end, source["end"])
        if left < right:
            fragments.append({"span_index": index, "text_range": {"start": left, "end": right}})
            position = span["position"]
            known.append(any(position[key] is not None for key in (
                "page", "section", "paragraph_index", "table_index", "cell", "region",
            )))
    location = (
        "unavailable" if not any(known) else "partial" if not all(known)
        else "single" if len(fragments) == 1 else "multiple"
    )
    return {
        "status": "mapped", "mapping_precision": precision,
        "raw_range": {"start": raw_start, "end": raw_end},
        "evidence_quote": element["text"][raw_start:raw_end],
        "source_fragments": fragments, "location_status": location,
    }


def validate_examples(data: dict[str, Any], documents: dict[str, Any]) -> int:
    """정제 예시와 명시적인 기대 원문 범위·인용·위치 조각을 비교한다."""
    require(data["fixture_kind"] == "synthetic_cleaning_mapping", "합성 예시 표시")
    require(data["cleaning_rules_version"] == data["mapping_version"] == "0.1.0", "매핑·규칙 버전")
    require(REQUIRED_CASE_IDS <= {case["case_id"] for case in data["cases"]}, "필수 정제·복원 사례 누락")
    by_id, probes = {}, 0
    covered_rules = set()
    for case in data["cases"]:
        key, source = case["case_id"], case["source"]
        require(bool(key) and key not in by_id, "사례 ID 중복")
        document = documents[source["document_id"]]
        element = next(item for item in document["elements"] if item["element_id"] == source["element_id"])
        validate_view(case, element)
        covered_rules.update(case["rule_ids"])
        require(isinstance(case["probes"], list) and bool(case["probes"]), "사례별 원문 복원 질의 누락")
        for probe in case["probes"]:
            require(recover_source(case, element, probe["cleaned_range"]) == probe["expected"], f"원문 복원 불일치: {key}")
            probes += 1
        by_id[key] = case
    require(ALL_RULES <= covered_rules, "정제·보존 규칙 예시 누락")
    for candidate in data["duplicate_candidates"]:
        require(candidate["action"] == "preserve", "미확인 중복 삭제")
        sources = [by_id[key]["source"] for key in candidate["case_ids"]]
        require(len({(item["document_id"], item["element_id"]) for item in sources}) == len(sources), "중복 출처 병합")
    return probes


def run_negative_checks(data: dict[str, Any], documents: dict[str, Any]) -> int:
    """복원·위치 유실과 보존 전제 위반이 합성 검사에서 거부되는지 확인한다."""
    mutations = [
        ("horizontal_space", ("output", "segments", 2, "source_range", "start"), 5),
        ("horizontal_space", ("probes", 0, "expected", "evidence_quote"), "신청서 1부"),
        ("nfc_expansion", ("probes", 0, "expected", "mapping_precision"), "exact"),
        ("mapping_unavailable", ("output", "mapping_status"), "complete"),
        ("unknown_location", ("probes", 0, "expected", "location_status"), "single"),
        ("duplicate_b", ("output", "cleaned_text"), ""),
        ("horizontal_space", ("context", "whitespace_mode"), "preserve"),
        ("trailing_space", ("probes", 1, "expected", "raw_range", "end"), 5),
        ("partial_location", ("probes", 0, "expected", "location_status"), "single"),
        ("cross_page", ("probes", 0, "expected", "source_fragments"), []),
        ("suspect_characters", ("output", "issues"), []),
        ("combined", ("output", "segments", 0, "source_range", "end"), 0),
        ("line_endings", ("probes",), []),
        (None, ("cases",), [case for case in data["cases"] if case["case_id"] != "nfc_hangul"]),
    ]
    for case_id, path, value in mutations:
        candidate = copy.deepcopy(data)
        target = candidate if case_id is None else next(
            case for case in candidate["cases"] if case["case_id"] == case_id
        )
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value
        try:
            validate_examples(candidate, documents)
        except ValueError:
            continue
        raise AssertionError(f"잘못된 정제·복원 예시를 거부하지 못함: {case_id}")
    return len(mutations)


def main() -> None:
    """합성 규칙 예시와 원문 복원 질의를 검증한다."""
    data = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))
    documents = load_documents(data)
    snapshot = copy.deepcopy(documents)
    probes = validate_examples(data, documents)
    require(documents == snapshot, "공통 문서 원문·구조 변경")
    print(f"합성 정제 {len(data['cases'])}건, 원문 복원 질의 {probes}건 검증 통과")
    count = run_negative_checks(data, documents)
    print(f"정제·복원 오류 예시 {count}건 거부 확인")


if __name__ == "__main__":
    main()
