from ai.extraction_merger import merge_extraction
from ai.extraction_normalizer import FIELDS
from ai.source_qualifiers import preserve_source_qualifiers


def document(*texts):
    return [
        {"text": text, "input_index": index, "source_location": {
            "locator_type": "pdf_text", "page": 1, "section": None, "paragraph_index": None,
            "table_index": None, "cell": None, "image_region": None,
            "locator_text": None, "location_note": None,
        }}
        for index, text in enumerate(texts)
    ]


def item(paragraphs, index, normalized):
    quote = paragraphs[index]["text"]
    return {"item_status": "present", "paragraph_index": index, "source_value": quote,
            "evidence_quote": quote, "normalized_value": normalized,
            "review_reasons": [], "review_note": None}


def test_adjacent_alternate_eligibility_basis_preserves_both_evidence_locations():
    paragraphs = document("1. 신청 자격", "1.1. 전체 학기 성적 3.0 이상",
                          "(공고일 현재 1학년 2학기 재학생인 경우 1학년 1학기 성적으로 지원)")
    fields = {field: [] for field in FIELDS}
    fields["eligibility_conditions"] = [item(paragraphs, 1, {
        "attribute": "성적", "subject": "재학생", "comparator": "at_least", "value": "3.0",
    })]
    result = merge_extraction({"fields": fields}, {
        "document_complete": True, "paragraphs": paragraphs, "date_candidates": [],
    })
    condition, supplement = result.result["fields"]["eligibility_conditions"]
    assert condition["evidence_quote"] == paragraphs[1]["text"]
    assert condition["review_required"]
    assert supplement["normalized_value"] is None
    assert supplement["evidence_quote"] == paragraphs[2]["text"]
    assert result.source_trace[supplement["item_id"]] == 2


def test_does_not_attach_conditional_note_in_another_section():
    paragraphs = document("1. 지원 자격", "1.1. 거주 기간 1년 이상",
                          "(전출한 경우에는 별도 심사 기준 적용)")
    paragraphs[2]["source_location"]["section"] = "다른 사업"
    data = {"eligibility_conditions": [item(paragraphs, 1, {"value": "거주 기간 1년"})]}
    preserve_source_qualifiers(data, paragraphs)
    assert len(data["eligibility_conditions"]) == 1
    assert not data["eligibility_conditions"][0]["review_reasons"]


def test_document_duties_and_single_file_only_apply_to_grounded_bundle():
    paragraphs = document(
        "5.1. 추천서 : 담당자가 작성 및 날인", "* 대체 서류(1, 2 모두 하나의 PDF 파일로 제출)",
        "1) 대체 검증서", "2) 참여 확인서", "일반 증명서",
    )
    group = {"requiredness": "conditional", "alternative_group_id": "ALT-1",
             "alternative_bundle_id": "ALT-1-B1", "bundle_operator": "all_of"}
    docs = [item(paragraphs, 0, {"name": "추천서", "requiredness": "required"}),
            item(paragraphs, 2, {"name": "대체 검증서", **group}),
            item(paragraphs, 3, {"name": "참여 확인서", **group}),
            item(paragraphs, 4, {"name": "일반 증명서", "requiredness": "required"})]
    [trace] = preserve_source_qualifiers({"required_documents": docs}, paragraphs)
    assert trace["input_index"] == 1
    assert docs[0]["normalized_value"]["condition"] == "담당자가 작성 및 날인"
    assert docs[1]["normalized_value"]["accepted_formats"] == ["PDF"]
    assert "하나의 PDF" in docs[2]["normalized_value"]["condition"]
    assert "condition" not in docs[3]["normalized_value"]
    assert docs[1]["evidence_quote"] == "1) 대체 검증서"
    docs[2]["normalized_value"]["alternative_bundle_id"] = "OTHER"
    assert preserve_source_qualifiers({"required_documents": docs}, paragraphs) == []
