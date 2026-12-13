import pytest

from ai.extraction_errors import OutputValidationError
from ai.extraction_merger import merge_extraction
from ai.extraction_normalizer import FIELDS
from tests.test_source_qualifiers import document, item


def merge(paragraphs, **supplied):
    fields = {field: supplied.get(field, []) for field in FIELDS}
    return merge_extraction({"fields": fields}, {
        "document_complete": True, "paragraphs": paragraphs, "date_candidates": [],
    })


@pytest.mark.parametrize("tail", [
    "증명서, 활동지원 확인서 등 해당자만 제출)",
    "확인서 또는 기관 추천서 중 반드시 하나 제출)",
])
def test_split_document_list_preserves_its_tail_as_review_evidence(tail):
    paragraphs = document("5.6. 지원 증빙서류", "(참여 증명서 또는 보호자 자격", tail)
    original = item(paragraphs, 1, {"name": "지원 증빙서류(참여 증명서 등)", "requiredness": "optional"})
    result = merge(paragraphs, required_documents=[original])
    first, second = result.result["fields"]["required_documents"]
    assert first["normalized_value"]["requiredness"] == "optional"
    assert first["normalized_value"]["alternative_group_id"] is None
    assert first["evidence_quote"] == paragraphs[1]["text"]
    assert first["review_required"]
    assert second["evidence_quote"] == tail
    assert second["normalized_value"] is None
    assert result.source_trace[second["item_id"]] == 2


def test_complete_list_and_unrelated_following_section_leave_document_unchanged():
    for texts in [
        ("5.6. 지원 증빙서류", "(재직증명서 또는 활동확인서 중 택1)", "6. 접수 안내"),
        ("5.6. 지원 증빙서류", "(재직증명서 또는 보호자 자격", "6. 접수 증명서 등 해당자만 제출)"),
        ("5.6. 지원 증빙서류", "(재직증명서 또는 보호자 자격", "증명서 등 해당자만 제출)"),
    ]:
        paragraphs = document(*texts)
        if texts[2].startswith("증명서"):
            paragraphs[2]["source_location"]["page"] = 2
        original = item(paragraphs, 1, {"name": "지원 증빙서류", "requiredness": "conditional"})
        [normalized] = merge(paragraphs, required_documents=[original]).result["fields"]["required_documents"]
        assert not normalized["review_required"]


def test_explicit_choose_one_keeps_existing_alternatives_separate():
    paragraphs = document("증빙서류는 재직증명서 또는 활동확인서 중 하나 제출")
    common = dict(requiredness="conditional", alternative_group_id="ALT-1",
                  alternative_set_operator="any_of", alternative_bundle_id="B1",
                  bundle_operator="all_of", alternative_clause_id="C1", clause_operator="any_of")
    docs = [item(paragraphs, 0, dict(name=name, **common)) for name in ("재직증명서", "활동확인서")]
    actual = merge(paragraphs, required_documents=docs).result["fields"]["required_documents"]
    assert [row["normalized_value"]["name"] for row in actual] == ["재직증명서", "활동확인서"]
    assert all(row["normalized_value"]["clause_operator"] == "any_of" and not row["review_required"] for row in actual)


def test_unique_menu_path_has_own_original_citation_and_keeps_general_method():
    paragraphs = document("7. 신청 방법 : 운영기관 홈페이지에서 신청",
                          "7.1. 운영기관 홈페이지 > 지원신청 > 청년 활동 참여",
                          "에서, 신청서 제출")
    general = item(paragraphs, 0, {"channel": "online", "actor": "신청자"})
    merged = merge(paragraphs, application_methods=[general])
    method, route = merged.result["fields"]["application_methods"]
    assert method["evidence_quote"] == paragraphs[0]["text"]
    assert method["normalized_value"]["endpoint"] == "운영기관 홈페이지"
    assert route["evidence_quote"] == "운영기관 홈페이지 > 지원신청 > 청년 활동 참여"
    assert route["normalized_value"]["endpoint"] == route["evidence_quote"]
    assert merged.source_trace[route["item_id"]] == 1


@pytest.mark.parametrize("extra", [
    ("7.1. 타 기관 홈페이지 > 지원신청 > 신청",),
    ("8.1. 운영기관 홈페이지 > 지원신청 > 신청",),
    ("7.1. 운영기관 홈페이지 > 지원신청 > 일반 전형", "7.2. 운영기관 홈페이지 > 지원신청 > 특별 전형"),
    ("7.1. 운영기관 홈페이지 > 자료실 > 양식 다운로드",),
    ("7.1. 운영기관 홈페이지 > 지원신청 > 기존 참여자 전용",),
])
def test_unrelated_or_competing_routes_are_not_inferred(extra):
    paragraphs = document("7. 신청 방법 : 운영기관 홈페이지에서 신청", *extra)
    general = item(paragraphs, 0, {"channel": "online"})
    [method] = merge(paragraphs, application_methods=[general]).result["fields"]["application_methods"]
    assert method["normalized_value"]["endpoint"] is None


def test_competing_paths_separated_by_continuation_are_not_inferred():
    paragraphs = document(
        "7. 신청 방법 : 운영기관 홈페이지에서 신청",
        "7.1. 운영기관 홈페이지 > 지원신청 > 일반 전형", "에서, 서류 제출",
        "일반 전형 심사 후 개별 연락", "7.2. 운영기관 홈페이지 > 지원신청 > 특별 전형",
    )
    general = item(paragraphs, 0, {"channel": "online"})
    [method] = merge(paragraphs, application_methods=[general]).result["fields"]["application_methods"]
    assert method["normalized_value"]["endpoint"] is None


def test_document_medium_string_still_fails_existing_schema():
    paragraphs = document("재학증명서는 전자파일로 제출")
    values = {"name": "재학증명서", "requiredness": "required", "document_medium": "전자파일"}
    with pytest.raises(OutputValidationError) as exc:
        merge(paragraphs, required_documents=[item(paragraphs, 0, values)])
    assert exc.value.reason == "SCHEMA_MISMATCH"
    values["document_medium"] = ["전자파일"]
    [valid] = merge(paragraphs, required_documents=[item(paragraphs, 0, values)]).result["fields"]["required_documents"]
    assert valid["normalized_value"]["document_medium"] == ["전자파일"]
