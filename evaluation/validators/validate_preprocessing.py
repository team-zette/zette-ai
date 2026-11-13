"""실제 등록 문서의 전처리 왕복 검사. 출력은 집계값으로 제한한다."""
from collections import Counter
from copy import deepcopy
import csv
import hashlib
import json
import re
from pathlib import Path
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from parser.document_parser import parse_document
from preprocessing import (build_common_document, clean_document, chunk_document,
                           recover_chunk, recover_source, select_model_input,
                           validate_mapping)

DOCUMENT_IDS = ("S01", "Y02", "B04", "S03")
TEST_BUDGET = 2000  # Unicode 코드 포인트, 모델 토큰·운영 예산 아님


def require(condition: bool, code: str) -> None:
    if not condition:
        raise ValueError(code)


def verify_parser_positions(parsed: dict, document: dict) -> None:
    """파서 메타데이터에서 직접 대조한다. 어댑터의 위치 변환 함수를 재사용하지 않는다."""
    elements = document["elements"]
    require(document["file_type"] == parsed["file_type"], "format_changed")
    if parsed["file_type"] in {"pdf", "image"}:
        pdf = parsed["file_type"] == "pdf"
        parts = parsed["pages"] if pdf else [parsed["result"]]
        cursor = 0
        for index, part in enumerate(parts):
            coords = part["coordinate_system"]
            surface = document["surfaces"][index]
            page = part["page"] if pdf else None
            require(surface == {"surface_id": f"surface_{index}", "kind": "page" if pdf else "image",
                                "page": page, "width": coords["width"], "height": coords["height"],
                                "unit": "point" if pdf else "pixel"}, "parser_surface_mismatch")
            require(coords["space"] == ("unrotated_page" if pdf else "original_image"),
                    "unconfirmed_coordinate_space")
            for block_index, block in enumerate(part["blocks"]):
                element = elements[cursor]
                cursor += 1
                span = element["source_spans"][0]
                position = span["position"]
                prefix = f"pages[{index}]" if pdf else "result"
                require(element["source_ref"] == f"{prefix}.blocks[{block_index}]" and
                        element["parent_id"] is None, "parser_reference_mismatch")
                require(position["page"] == page, "parser_page_mismatch")
                box = block["bbox"]
                x0, y0, x1, y1 = box
                valid = 0 <= x0 < x1 <= coords["width"] and 0 <= y0 < y1 <= coords["height"]
                if valid:
                    region = position["region"]
                    require(region is not None and
                            [region["x"], region["y"], region["x"] + region["width"],
                             region["y"] + region["height"]] == list(box) and
                            position["surface_id"] == surface["surface_id"], "parser_region_mismatch")
                else:
                    require(position["region"] is None and position["surface_id"] is None,
                            "invented_region")
                method = {"native": "text", "ocr": "ocr"}.get(block.get("source"), "unknown") if pdf else "ocr"
                require(span["extraction_method"] == method, "parser_method_mismatch")
                require(all(position[k] is None for k in ("section", "paragraph_index", "table_index", "cell")),
                        "invented_structure")
        require(cursor == len(elements) and len(document["surfaces"]) == len(parts), "parser_count_mismatch")
    else:
        require(not document["surfaces"], "invented_surface")
        docx = parsed["file_type"] == "docx"
        nodes = parsed["result"]["structure_nodes" if docx else "blocks"]
        require(len(nodes) == len(elements), "parser_count_mismatch")
        ref_ids = {node["ref"]: e["element_id"] for node, e in zip(nodes, elements)} if docx else {}
        for index, (node, element) in enumerate(zip(nodes, elements)):
            span = element["source_spans"][0]
            position = span["position"]
            require(span["extraction_method"] == "text", "parser_method_mismatch")
            require(all(position[k] is None for k in ("page", "surface_id", "region")), "invented_page")
            if docx:
                require(element["source_ref"] == f"result.structure_nodes/{node['ref']}" and
                        element["parent_id"] == ref_ids.get(node["parent_ref"]) and
                        element["kind"] == node["kind"] and element["grid"] == node.get("grid") and
                        element["heading_level"] == node.get("heading_level"), "parser_hierarchy_mismatch")
                require(position["section"] is None and
                        position["paragraph_index"] == node.get("paragraph_index") and
                        position["table_index"] == node.get("table_index"), "parser_logical_position_mismatch")
                grid = node.get("grid")
                if grid is None:
                    require(position["cell"] is None, "invented_cell")
                else:
                    addresses = position["cell"].split(":")
                    endpoints = []
                    for address in addresses:
                        match = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)", address)
                        require(match is not None, "invalid_cell_address")
                        column = 0
                        for letter in match[1]:
                            column = column * 26 + ord(letter) - ord("A") + 1
                        endpoints.append((int(match[2]) - 1, column - 1))
                    require(endpoints[0] == (grid["row"], grid["column"]) and
                            endpoints[-1] == (grid["row"] + grid["row_span"] - 1,
                                              grid["column"] + grid["column_span"] - 1), "parser_cell_mismatch")
            else:
                # HWP 레코드의 paragraph_N은 1 기반, 공통 위치는 절 안 0 기반이다.
                match = re.fullmatch(r"(Section[0-9]+)/paragraph_([1-9][0-9]*)", node.get("location", ""))
                require(match is not None, "location_unavailable")
                require(element["source_ref"] == f"result.blocks[{index}]" and element["parent_id"] is None,
                        "parser_reference_mismatch")
                require(position["section"] == match[1] and position["paragraph_index"] + 1 == int(match[2]) and
                        position["table_index"] is None and position["cell"] is None, "parser_logical_position_mismatch")
    for element in elements:
        require(len(element["source_spans"]) == 1 and element["source_spans"][0]["text_range"] == (
            None if element["text"] is None else {"start": 0, "end": len(element["text"])}), "parser_range_mismatch")


def compare_parsed(parsed: dict, document_id: str) -> dict:
    """같은 파서 출력에서 보존·복원·완전 분류를 확인하고 집계만 반환한다."""
    require(parsed.get("status") == "success", "parse_failed")
    snapshot = deepcopy(parsed)
    times = {}

    def timed(name, operation):
        start = perf_counter()
        result = operation()
        times[name] = round(perf_counter() - start, 6)
        return result

    document = timed("structure", lambda: build_common_document(parsed))
    verify_parser_positions(parsed, document)
    original = deepcopy(document)
    cleaned = timed("cleaning", lambda: clean_document(document, document_id=document_id))
    clean_snapshot = deepcopy(cleaned)
    disabled = timed("selection_disabled", lambda: select_model_input(cleaned, enabled=False))
    selected = timed("selection_enabled", lambda: select_model_input(cleaned))
    result = timed("chunking_including_selection", lambda: chunk_document(
        cleaned, budget=TEST_BUDGET, measure=len))
    require(parsed == snapshot and document == original and cleaned == clean_snapshot,
            "input_mutated")
    require(all(value["document"] == original and value["views"] == cleaned["views"]
                for value in (disabled, selected, result)), "source_or_view_changed")
    require(disabled["input_selection"]["entries"] == selected["input_selection"]["entries"],
            "unapproved_exclusion")
    require(document["document_structure_version"] == "0.1.0", "structure_version")
    elements = {e["element_id"]: e for e in document["elements"]}
    if parsed["file_type"] == "pdf":
        parser_texts = [b["text"] for p in parsed["pages"] for b in p["blocks"]]
    elif parsed["file_type"] == "docx":
        parser_texts = [n["text"] for n in parsed["result"]["structure_nodes"]]
    else:
        parser_texts = [b["text"] for b in parsed["result"]["blocks"]]
    require([e["text"] for e in elements.values()] == parser_texts, "parser_text_changed")
    for element in elements.values():
        require(set(element) == {"element_id", "source_ref", "parent_id", "kind", "text",
                                 "heading_level", "grid", "source_spans"}, "element_shape")
        for span in element["source_spans"]:
            require(set(span["position"]) == {"surface_id", "page", "section", "paragraph_index",
                                              "table_index", "cell", "region", "note"}, "position_shape")
    require(len(elements) == len(document["elements"]), "duplicate_id")
    require(all(e["parent_id"] is None or e["parent_id"] in elements
                for e in elements.values()), "missing_parent")
    output = result["chunking"]
    require(output["retained_element_ids"] == list(elements), "missing_original_id")
    require(not output["document_not_found_allowed"], "not_found_permission")
    coverage = {v["source"]["element_id"]: [] for v in cleaned["views"]}
    locations = Counter()

    def check_evidence(evidence, key):
        require(evidence["status"] == "mapped", "recovery_failed")
        element = elements[key]
        bounds = evidence["raw_range"]
        require(evidence["evidence_quote"] == element["text"][bounds["start"]:bounds["end"]],
                "quote_mismatch")
        cursor = bounds["start"]
        for fragment in evidence["source_fragments"]:
            span = element["source_spans"][fragment["span_index"]]
            require(fragment["position"] == span["position"] and
                    fragment["extraction_method"] == span["extraction_method"], "position_changed")
            a, b = fragment["text_range"]["start"], fragment["text_range"]["end"]
            require(a == cursor and a < b <= bounds["end"] and
                    span["text_range"]["start"] <= a < b <= span["text_range"]["end"],
                    "fragment_gap")
            cursor = b
        require(cursor == bounds["end"], "missing_location_fragments")
        require(evidence["location_status"] in {"single", "multiple"}, "location_unavailable")
        locations[evidence["location_status"]] += 1

    for view in cleaned["views"]:
        key = view["source"]["element_id"]
        require(view["source"]["document_id"] == document_id, "wrong_document_id")
        validate_mapping(view, elements[key])
        text = view["output"]["cleaned_text"]
        if text:
            check_evidence(recover_source(cleaned, document_id=document_id, element_id=key,
                                         cleaned_range={"start": 0, "end": len(text)}), key)
    body_count = 0
    for chunk in output["chunks"]:
        require(chunk["measured_size"] == len(chunk["text"]) <= TEST_BUDGET, "budget_exceeded")
        for part in chunk["parts"]:
            evidence = recover_chunk(result, document_id=document_id, chunk_id=chunk["chunk_id"],
                                     chunk_range=part["chunk_range"])
            if part["role"] == "synthetic":
                require(evidence["status"] == "synthetic_content", "synthetic_quote")
                continue
            key = part["source"]["element_id"]
            check_evidence(evidence, key)
            if part["role"] == "body":
                body_count += 1
                coverage[key].append(part["view_range"])
    for item in output["deferred"]:
        key = item["source"]["element_id"]
        require(item["view_range"] is not None and bool(item["reason"]), "untraceable_deferred")
        coverage[key].append(item["view_range"])
        check_evidence(item["evidence"], key)
    require(not output["excluded"], "unapproved_exclusion")
    for view in cleaned["views"]:
        cursor = 0
        for bounds in sorted(coverage[view["source"]["element_id"]], key=lambda r: r["start"]):
            require(bounds["start"] == cursor and bounds["end"] > cursor, "coverage_gap_or_overlap")
            cursor = bounds["end"]
        require(cursor == len(view["output"]["cleaned_text"]), "coverage_incomplete")
    require(output["has_unprocessed_ranges"] == bool(output["deferred"]), "deferred_status")
    return {
        "id": document_id, "format": document["file_type"], "status": "passed",
        "elements_before_after": [len(original["elements"]), len(result["document"]["elements"])],
        "element_kinds": dict(Counter(e["kind"] for e in elements.values())),
        "raw_chars": sum(len(e["text"]) for e in elements.values() if isinstance(e["text"], str)),
        "cleaned_chars": sum(len(v["output"]["cleaned_text"]) for v in cleaned["views"]),
        "serialized_chars": sum(len(c["text"]) for c in output["chunks"]),
        "chunks": len(output["chunks"]), "body_parts": body_count,
        "excluded": len(output["excluded"]), "deferred": len(output["deferred"]),
        "deferred_chars": sum(d["view_range"]["end"] - d["view_range"]["start"] for d in output["deferred"]),
        "deferred_reasons": dict(Counter(d["reason"] for d in output["deferred"])),
        "recovery_locations": dict(locations), "seconds": times,
        "exclusion_template": "not_reviewed; no_exclusion",
    }


def main() -> int:
    """등록 SHA-256을 확인하고 지정된 네 문서를 검사한다. 누락·실패는 비정상 종료."""
    directory = ROOT / "evaluation" / "documents"
    with (directory / "document_registry.csv").open(encoding="utf-8") as handle:
        registry = {row["id"]: row for row in csv.DictReader(handle)}
    reports = []
    for key in DOCUMENT_IDS:
        try:
            row = registry[key]
            path = directory / row["local_file"]
            require(hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"], "hash_mismatch")
            start = perf_counter()
            parsed = parse_document(str(path))
            parse_seconds = round(perf_counter() - start, 6)
            report = compare_parsed(parsed, key)
            report["seconds"]["parsing"] = parse_seconds
            reports.append(report)
        except Exception as exc:
            # 예외 메시지/경로/원문을 출력하지 않는다.
            reports.append({"id": key, "status": "failed", "error_type": type(exc).__name__})
    print(json.dumps({"budget": TEST_BUDGET, "measure": "unicode_codepoints_len_not_tokens",
                      "documents": reports}, ensure_ascii=False, indent=2))
    return int(any(r["status"] != "passed" for r in reports))


if __name__ == "__main__":
    sys.exit(main())
