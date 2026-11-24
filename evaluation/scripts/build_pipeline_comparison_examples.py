#!/usr/bin/env python3
"""프롬프트 합성 예시에서 독립 A/B/C 재생 fixture를 생성한다."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ai.versions import ANALYSIS_VERSION  # noqa: E402

SOURCE_PATH = ROOT / "evaluation" / "examples" / "extraction_prompt_examples.json"
OUTPUT_PATH = ROOT / "evaluation" / "examples" / "pipeline_comparison_examples.json"
DATE_FIELDS = {"periods", "final_deadlines"}


def matching_candidate_ids(
    field_name: str,
    item: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> list[str]:
    """합성 항목에 대응하는 수작업 날짜 후보 ID를 찾는다."""
    if field_name not in DATE_FIELDS:
        return []
    normalized = item.get("normalized_value")
    if isinstance(normalized, dict) and normalized.get("date_type") == "conflict":
        conflict_values = set(normalized.get("conflict_values", []))
        return [
            candidate["candidate_id"]
            for candidate in candidates
            if candidate["normalized_value"].get("start_iso") in conflict_values
        ]
    return [
        candidate["candidate_id"]
        for candidate in candidates
        if candidate["source_location"] == item.get("source_location")
    ]


def decision_code(item: dict[str, Any], candidate_ids: list[str]) -> str:
    """fixture 항목의 합성 결합 결정 코드를 선택한다."""
    normalized = item.get("normalized_value")
    if isinstance(normalized, dict) and normalized.get("date_type") == "conflict":
        return "SOURCE_CONFLICT"
    if candidate_ids:
        return "RULE_GEMINI_AGREEMENT"
    if item.get("item_status") == "not_found":
        return "NO_EXTRACTED_VALUE"
    if item.get("item_status") == "insufficient_evidence":
        return "NORMALIZATION_UNRESOLVED"
    if normalized is None:
        return "GEMINI_ONLY_DIRECT_EVIDENCE"
    return "GEMINI_CONTEXT_SELECTION"


def build_merge_records(case: dict[str, Any]) -> list[dict[str, Any]]:
    """C 결과의 모든 항목에 대해 평가용 결합 기록을 만든다."""
    records: list[dict[str, Any]] = []
    candidates = case["input"]["date_candidates"]
    for field_name, items in case["expected_response"]["fields"].items():
        for item in items:
            candidate_ids = matching_candidate_ids(field_name, item, candidates)
            records.append(
                {
                    "record_id": f"MR-{len(records) + 1:03d}",
                    "field_name": field_name,
                    "item_id": item["item_id"],
                    "rule_candidate_ids": candidate_ids,
                    "decision_code": decision_code(item, candidate_ids),
                }
            )
    return records


def build_fixture(case: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    """수작업 예상 응답 한 건을 A/B/C 비교 fixture로 변환한다."""
    response = copy.deepcopy(case["expected_response"])
    return {
        "comparison_schema_version": "1.0.0",
        "fixture_id": case["example_id"],
        "title": case["title"],
        "synthetic": True,
        "fixture_kind": "pipeline_comparison_replay",
        "execution_origin": "FIXTURE_REPLAY",
        "measurement_status": "not_measured",
        "input_variant": "PREPROCESSING_ON",
        "versions": {
            "analysis_version": ANALYSIS_VERSION,
            "prompt_version": source["prompt_version"],
            "preprocessing_version": "0.1.0",
            "rule_version": "date-rules-v1",
            "result_schema_version": source["result_schema_version"],
        },
        "document_complete": case["input"]["document_complete"],
        "runs": [
            {
                "mode": "RULE_ONLY",
                "payload": {
                    "payload_type": "rule_candidates",
                    "candidate_origin": "synthetic_replay",
                    "date_candidates": copy.deepcopy(case["input"]["date_candidates"]),
                },
            },
            {
                "mode": "GEMINI_ONLY",
                "payload": {
                    "payload_type": "gemini_evaluation",
                    "response_origin": "synthetic_replay",
                    "response": copy.deepcopy(response),
                },
            },
            {
                "mode": "HYBRID",
                "payload": {
                    "payload_type": "hybrid_result",
                    "response_origin": "synthetic_replay",
                    "result": copy.deepcopy(response),
                    "merge_records": build_merge_records(case),
                },
            },
        ],
    }


def main() -> int:
    """세 합성 fixture를 결정론적으로 생성한다."""
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    fixtures = [build_fixture(case, source) for case in source["examples"]]
    output = {
        "description": (
            "A/B/C 구조 검증용 합성 재생 fixture. 실제 규칙 실행, Gemini 호출, "
            "성능 측정 또는 운영 성공 결과가 아니다."
        ),
        "fixtures": fixtures,
    }
    OUTPUT_PATH.write_text(
        json.dumps(output, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"generated: {OUTPUT_PATH.relative_to(ROOT)} ({len(fixtures)} fixtures)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
