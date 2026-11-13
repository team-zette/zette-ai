"""최초 원문 범위·Unicode 변환·삭제 경계와 실행별 출처를 검증한다."""
from copy import deepcopy
import json
from pathlib import Path
import random
import sys
import unicodedata

import pytest

from preprocessing import clean_document, preprocess_document, recover_source, validate_mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "docs/validators"))
from validate_common_document_examples import load_documents
from validate_text_cleaning_examples import reference_text


def document(text):
    return {"document_structure_version": "0.1.0", "file_type": "pdf",
            "order_status": "unknown", "surfaces": [], "elements": [{
                "element_id": "p", "source_ref": "block_0", "parent_id": None,
                "kind": "paragraph", "text": text, "heading_level": None, "grid": None,
                "source_spans": [{"text_range": {"start": 0, "end": len(text)},
                                  "extraction_method": "text", "position": {
                                      "surface_id": None, "page": None, "section": None,
                                      "paragraph_index": None, "table_index": None,
                                      "cell": None, "region": None, "note": "미확보"}}]}]}


def clean(text, prose=False):
    return clean_document(document(text), document_id="run/doc",
                          prose_contexts={"p": "검수한 일반 문장"} if prose else None)


def recover(result, start, end, element_id="p", document_id="run/doc"):
    return recover_source(result, document_id=document_id, element_id=element_id,
                          cleaned_range={"start": start, "end": end})


def test_existing_design_cases_and_queries():
    data = json.loads((ROOT / "docs/examples/text_cleaning_examples.json").read_text())
    documents = load_documents(data)
    snapshot = deepcopy(documents)
    for case in data["cases"]:
        if case["case_id"] == "mapping_unavailable":
            continue  # 외부 손상 매핑은 아래 복구/거부 테스트로 검사한다.
        doc_id = case["source"]["document_id"]
        element_id = case["source"]["element_id"]
        contexts = {element_id: "합성 설계 예시의 검수 문맥"} if case["context"]["whitespace_mode"] == "prose" else None
        result = clean_document(documents[doc_id], document_id=doc_id, prose_contexts=contexts)
        view = next(v for v in result["views"] if v["source"]["element_id"] == element_id)
        assert view["output"]["cleaned_text"] == case["output"]["cleaned_text"], case["case_id"]
        assert view["output"]["issues"] == case["output"]["issues"]
        for probe in case["probes"]:
            actual = recover_source(result, document_id=doc_id, element_id=element_id,
                                    cleaned_range=probe["cleaned_range"])
            expected = probe["expected"]
            for key, value in expected.items():
                if key == "source_fragments":
                    assert [{k: f[k] for k in ("span_index", "text_range")}
                            for f in actual[key]] == value, case["case_id"]
                else:
                    assert actual[key] == value, case["case_id"]
    assert documents == snapshot


def test_preserve_default_and_prose_evidence():
    raw = " \t정렬\t  값 \n\n\n  다음\u00a0 "
    assert clean(raw)["views"][0]["output"]["cleaned_text"] == raw
    result = clean(raw, prose=True)
    assert result["views"][0]["output"]["cleaned_text"] == " \t정렬 값\n\n  다음"
    with pytest.raises(ValueError):
        clean_document(document(raw), document_id="id", prose_contexts={"p": " "})
    with pytest.raises(ValueError):
        clean_document(document(raw), document_id="id", prose_contexts={"missing": "검수"})


@pytest.mark.parametrize("raw,expected", [
    ("각 😀", "각 😀"), ("\u0344", "\u0308\u0301"),
    ("a\u0315\u0300", "à\u0315"), ("① ㎏ ２０２６", "① ㎏ ２０２６"),
    ("\u0f73", unicodedata.normalize("NFC", "\u0f73")),
    ("가\r\n나\r다", "가\n나\n다"),
])
def test_unicode_and_original_quotes(raw, expected):
    result = clean(raw)
    assert result["views"][0]["output"]["cleaned_text"] == expected
    assert recover(result, 0, len(expected))["evidence_quote"] == raw
    assert recover(result, 0, len(expected))["mapping_precision"] == "exact"


def test_nfc_partial_expansion_requires_review():
    result = clean("\u0344")
    mapped = recover(result, 0, 1)
    assert mapped["raw_range"] == {"start": 0, "end": 1}
    assert mapped["evidence_quote"] == "\u0344"
    assert mapped["mapping_precision"] == "expanded"
    assert "normalization_uncertain" in mapped["review_reasons"]
    assert mapped["review_required"]


def test_deletion_boundaries_and_composed_blank_lines():
    result = clean("A  \r\n \r\n\t\r\nB ", prose=True)
    assert result["views"][0]["output"]["cleaned_text"] == "A\n\nB"
    assert recover(result, 0, 1)["evidence_quote"] == "A"
    assert recover(result, 0, 4)["evidence_quote"] == "A  \r\n \r\n\t\r\nB"
    assert recover(result, 3, 4)["evidence_quote"] == "B"
    assert recover(result, 1, 2)["mapping_precision"] == "expanded"
    segment = next(s for s in result["views"][0]["output"]["segments"] if "blank_lines" in s["rules"])
    assert segment["rules"] == ["line_endings", "trailing_space", "blank_lines"]


def test_empty_containers_and_whitespace_cells():
    doc = document("  \t")
    doc["elements"].append({**deepcopy(doc["elements"][0]), "element_id": "empty", "text": "", "source_spans": []})
    doc["elements"].append({"element_id": "table", "text": None})
    result = clean_document(doc, document_id="id", prose_contexts={"p": "검수"})
    assert len(result["views"]) == 2
    assert [v["output"]["cleaned_text"] for v in result["views"]] == ["", ""]
    assert result["views"][1]["output"]["segments"] == []
    assert recover(result, 0, 0, document_id="id")["status"] == "invalid_selection"


def test_corruption_ranges_and_repeated_text_are_preserved():
    raw = "�\x00\u200b\ufeff\x01\ud800 O0 😀 반복 반복"
    result = clean(raw)
    assert result["views"][0]["output"]["cleaned_text"] == raw
    assert [i["source_range"]["start"] for i in result["views"][0]["output"]["issues"]] == list(range(6))
    start = raw.rindex("반복")
    assert recover(result, start, start + 2)["raw_range"] == {"start": start, "end": start + 2}


def test_multiple_pages_partial_location_and_snapshot():
    doc = document("앞\r\n뒤")
    first = doc["elements"][0]["source_spans"][0]
    first["text_range"]["end"] = 3
    first["position"]["page"] = 1
    second = deepcopy(first)
    second["text_range"] = {"start": 3, "end": 4}
    second["position"]["page"] = 2
    doc["elements"][0]["source_spans"].append(second)
    snapshot = deepcopy(doc)
    result = clean_document(doc, document_id="run/doc")
    mapped = recover(result, 0, 3)
    assert mapped["location_status"] == "multiple"
    assert [f["position"]["page"] for f in mapped["source_fragments"]] == [1, 2]
    assert mapped["evidence_quote"] == "앞\r\n뒤"
    mapped["source_fragments"][0]["position"]["page"] = 99
    assert doc == snapshot and result["document"] == snapshot
    doc["elements"][0]["text"] = "변경"
    assert recover(result, 0, 3)["evidence_quote"] == "앞\r\n뒤"
    result["document"]["elements"][0]["source_spans"][1]["position"]["page"] = None
    mapped = recover(result, 0, 3)
    assert mapped["location_status"] == "partial"
    assert mapped["review_required"]


def test_corrupt_mapping_rebuilt_only_for_identical_cleaned_text():
    result = clean("A  B", prose=True)
    view = result["views"][0]
    view["output"]["segments"] = []
    with pytest.raises(ValueError):
        validate_mapping(view, result["document"]["elements"][0])
    mapped = recover(result, 2, 3)
    assert mapped["evidence_quote"] == "B" and mapped["mapping_rebuilt"]
    view["output"]["cleaned_text"] = "invented"
    assert recover(result, 0, 1)["status"] == "mapping_unavailable"
    assert recover(result, 0, 1)["evidence_quote"] is None
    assert recover(result, 0, 1, document_id="other")["status"] == "source_mismatch"


@pytest.mark.parametrize("start,end", [(True, 2), (-1, 1), (0, 99), (0, 0), (1, 0), (0.0, 1)])
def test_invalid_selections(start, end):
    assert recover(clean("abc"), start, end)["status"] == "invalid_selection"


def test_parser_integration_and_failure():
    parsed = {"status": "success", "file_type": "hwp", "result": {
        "blocks": [{"text": "가\r\n끝", "location": "Section2/paragraph_3"}]}}
    result = preprocess_document(parsed, document_id="run/doc")
    mapped = recover(result, 0, 3, element_id="element_0")
    assert mapped["evidence_quote"] == "가\r\n끝"
    assert mapped["source_fragments"][0]["position"]["section"] == "Section2"
    failure = {"status": "failure", "error": {"code": "OCR_FAILED"}}
    assert preprocess_document(failure, document_id="id") == failure


def test_generated_unicode_composition_and_coverage():
    randomizer = random.Random(12)
    alphabet = list(" A\t\r\n\u00a0각😀\u0344\u0300\u0315\u0f73�")
    for _ in range(150):
        raw = "".join(randomizer.choices(alphabet, k=40))
        for mode in ("preserve", "prose"):
            result = clean(raw, prose=mode == "prose")
            view = result["views"][0]
            assert view["output"]["cleaned_text"] == reference_text(raw, mode)
            validate_mapping(view, result["document"]["elements"][0])
            for segment in view["output"]["segments"]:
                a, b = segment["cleaned_range"].values()
                if a < b:
                    mapped = recover(result, a, b)
                    x, y = mapped["raw_range"].values()
                    assert mapped["evidence_quote"] == raw[x:y]
                    assert mapped["mapping_precision"] == "exact"


def test_repair_returns_explicit_unavailable_view_without_mutation():
    from preprocessing import repair_mapping
    result = clean("원문")
    view = result["views"][0]
    view["output"]["cleaned_text"] = "다른 문자열"
    snapshot = deepcopy(view)
    repaired = repair_mapping(view, result["document"]["elements"][0], document_id="run/doc")
    assert repaired["output"]["mapping_status"] == "unavailable"
    assert repaired["output"]["segments"] == []
    assert repaired["output"]["mapping_note"]
    assert view == snapshot


def test_corrupt_span_keeps_quote_without_inventing_location():
    result = clean("원문")
    result["document"]["elements"][0]["source_spans"][0]["text_range"]["end"] = 1
    mapped = recover(result, 0, 2)
    assert mapped["evidence_quote"] == "원문"
    assert mapped["source_fragments"] == []
    assert mapped["location_status"] == "unavailable"
    assert mapped["review_required"]


def test_boolean_mapping_indices_are_rejected_and_rebuilt():
    result = clean("x")
    view = result["views"][0]
    view["output"]["segments"][0]["source_range"]["end"] = True
    with pytest.raises(ValueError):
        validate_mapping(view, result["document"]["elements"][0])
    mapped = recover(result, 0, 1)
    assert mapped["evidence_quote"] == "x"
    assert mapped["mapping_rebuilt"]


def test_long_text_keeps_repeated_source_offsets():
    raw = "가\r\n안내  제출 😀\n" * 1000
    result = clean(raw, prose=True)
    text = result["views"][0]["output"]["cleaned_text"]
    start = text.rindex("제출")
    expected = raw.rindex("제출")
    assert recover(result, start, start + 2)["raw_range"] == {"start": expected, "end": expected + 2}


def test_runtime_public_examples():
    data = json.loads((ROOT / "docs/examples/text_cleaning_examples.json").read_text())
    for case in data["runtime_cases"]:
        result = clean(case["raw"], prose=case["whitespace_mode"] == "prose")
        assert result["views"][0]["output"]["cleaned_text"] == case["cleaned_text"]
        for probe in case["probes"]:
            mapped = recover(result, *probe["cleaned_range"])
            assert mapped["evidence_quote"] == probe["evidence_quote"]
            assert mapped["mapping_precision"] == probe["mapping_precision"]


@pytest.mark.parametrize("file_type", ["pdf", "docx", "hwp", "image"])
def test_original_element_identity_hierarchy_and_locations_survive_cleaning(file_type):
    path = ROOT / "docs/examples/common_documents" / f"{file_type}.json"
    source = json.loads(path.read_text())["output"]
    snapshot = deepcopy(source)
    text_elements = {e["element_id"]: e for e in source["elements"] if e["text"] is not None}
    result = clean_document(source, document_id="run/doc")
    assert result["document"] == source == snapshot
    assert [v["source"]["element_id"] for v in result["views"]] == list(text_elements)
    for view in result["views"]:
        element = text_elements[view["source"]["element_id"]]
        assert view["source"]["document_id"] == "run/doc"
        text = view["output"]["cleaned_text"]
        if text:
            mapped = recover(result, 0, len(text), element_id=element["element_id"])
            assert mapped["evidence_quote"] == element["text"]
            for fragment in mapped["source_fragments"]:
                span = element["source_spans"][fragment["span_index"]]
                assert fragment["position"] == span["position"]
                assert fragment["extraction_method"] == span["extraction_method"]
                fragment["position"]["note"] = "returned copy only"
    assert result["document"] == source == snapshot
    # 반환 원본도 호출자 원본과 가변 객체를 공유하지 않는다.
    result["document"]["elements"][0]["source_spans"].clear()
    assert source == snapshot


def test_identical_paragraphs_keep_distinct_original_ids_and_pages():
    source = document("가  😀")
    first = source["elements"][0]
    first["source_spans"][0]["position"]["page"] = 1
    second = deepcopy(first)
    second.update(element_id="p2", source_ref="block_1")
    second["source_spans"][0]["position"]["page"] = 2
    source["elements"].append(second)
    snapshot = deepcopy(source)
    result = clean_document(source, document_id="run/doc",
                            prose_contexts={"p": "합성 일반 문장", "p2": "합성 일반 문장"})
    assert [v["output"]["cleaned_text"] for v in result["views"]] == ["가 😀", "가 😀"]
    for element_id, page in (("p", 1), ("p2", 2)):
        mapped = recover(result, 0, 1, element_id=element_id)
        assert mapped["raw_range"] == {"start": 0, "end": 2}
        assert mapped["source_fragments"][0]["position"]["page"] == page
    assert recover(result, 0, 1, element_id="missing")["status"] == "source_mismatch"
    assert recover(result, 0, 1, document_id="another-run/doc")["status"] == "source_mismatch"
    assert source == result["document"] == snapshot


@pytest.mark.parametrize("basis", [None, "", " \t", 0, False, []])
def test_unconfirmed_prose_is_rejected_during_creation_validation_and_repair(basis):
    from preprocessing import repair_mapping

    with pytest.raises(ValueError):
        clean_document(document("A  B"), document_id="run/doc", prose_contexts={"p": basis})
    result = clean("A  B", prose=True)
    view = result["views"][0]
    view["context"]["basis"] = basis
    element = result["document"]["elements"][0]
    with pytest.raises(ValueError):
        validate_mapping(view, element)
    # 유효한 매핑과 유실된 매핑 모두 검수 근거 없이 승인하지 않는다.
    for segments in (deepcopy(view["output"]["segments"]), []):
        view["output"]["segments"] = segments
        snapshot = deepcopy(view)
        repaired = repair_mapping(view, element, document_id="run/doc")
        assert repaired["output"]["mapping_status"] == "unavailable"
        assert repaired["output"]["segments"] == []
        assert repaired["output"]["mapping_note"]
        assert recover(result, 0, 3)["status"] == "mapping_unavailable"
        assert view == snapshot
