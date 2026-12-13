from copy import deepcopy

import pytest

from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.extraction_validator import validate_cross_field_consistency, validate_grounding


PATH = "7.1. 재단 홈페이지 > 지원신청 > 장학생 선발 안내"
ACTION = "신청서 작성 및 서류 스캔 파일 업로드 후 제출"


def fixed_response(paragraphs):
    document = {
        "document_complete": True,
        "paragraphs": [
            {"text": text, "source_location": {"locator_type": "pdf_text", "page": page}}
            for text, page in paragraphs
        ],
        "date_candidates": [],
    }
    fields = {field: [] for field in FIELDS}
    fields["required_actions"] = [{
        "item_status": "present", "paragraph_index": 0, "source_value": PATH,
        "evidence_quote": PATH, "normalized_value": {
            "action": ACTION, "mandatory": True, "timing_relation": "unknown",
        },
        "review_reasons": ["normalization_uncertain", "evidence_insufficient"],
        "review_note": "행동의 원문 근거를 확인해야 합니다.",
    }]
    source_trace = {}
    result = normalize_extraction({"fields": deepcopy(fields)}, document, source_trace=source_trace)
    validate_grounding(result, document, source_trace=source_trace)
    validate_cross_field_consistency(result)
    return result["fields"]["required_actions"][0]


@pytest.mark.parametrize("paragraphs", [
    [(f"{PATH}\n에서, {ACTION}", 2)],
    [(PATH, 2), (f"에서, {ACTION}", 2)],
])
def test_navigation_quote_repoints_to_unique_action_continuation(paragraphs):
    action = fixed_response(paragraphs)
    assert action["source_value"] == ACTION
    assert action["evidence_quote"].endswith(f"에서, {ACTION}")
    assert action["source_location"]["page"] == 2
    assert action["normalized_value"]["due_date"] is None
    assert action["normalized_value"]["dependency_item_ids"] == []


@pytest.mark.parametrize("continuation", [
    [(f"에서, {ACTION}", 3)],
    [(f"참고: {ACTION}", 2)],
    [(f"에서, {ACTION}할 필요 없음", 2)],
    [(f"에서, {ACTION}; {ACTION}", 2)],
    [],
])
def test_navigation_alone_cannot_support_an_action(continuation):
    action = fixed_response([(PATH, 2), *continuation])
    assert action["item_status"] == "insufficient_evidence"
    assert action["normalized_value"] is None
    assert "evidence_insufficient" in action["review_reasons"]
