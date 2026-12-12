import json

import pytest

from ai.extraction_normalizer import FIELDS, normalize_extraction
from ai.extraction_validator import validate_grounding
from ai.gemini_input import serialize_gemini_input
from extraction import ExtractionInputConfig, adapt_extraction_input, restore_extraction_sources
from extraction.input_adapter import add_display_location_hints
from preprocessing import build_common_document


QUOTE = "Applicants must be enrolled"


def parsed_source(kind, box, *, oriented=True):
    base = {"status": "success"}
    part = {
        "page": 1,
        "display_orientation_verified": oriented,
        "blocks": [{"text": QUOTE, "bbox": box, "source": "ocr" if kind == "scan" else "native"}],
    }
    if kind in {"pdf", "scan"}:
        part["coordinate_system"] = {
            "space": "unrotated_page", "unit": "point", "width": 100, "height": 300,
        }
        return {**base, "file_type": "pdf", "pages": [part]}
    if kind in {"jpg", "png"}:
        part["coordinate_system"] = {
            "space": "original_image", "unit": "pixel", "width": 100, "height": 300,
        }
        return {**base, "file_type": "image", "result": part}
    grid = {"row": 0, "column": 0, "row_span": 2, "column_span": 2}
    if kind == "hwp":
        part["blocks"] = [{"text": QUOTE, "location": "Section0/paragraph_1", "table_index": 0, "grid": grid}]
    else:
        part["structure_nodes"] = [
            {"ref": "t", "parent_ref": None, "kind": "table", "text": None, "table_index": 0},
            {"ref": "c", "parent_ref": "t", "kind": "cell", "text": None, "table_index": 0, "grid": grid},
            {"ref": "p", "parent_ref": "c", "kind": "paragraph", "text": QUOTE,
             "table_index": 0, "paragraph_index": 0},
        ]
    return {**base, "file_type": kind, "result": part}


def fixed_response(common):
    adapted = adapt_extraction_input(common, document_id="location-hints",
                                     config=ExtractionInputConfig(budget=10000, measure=len))
    fields = {field: [] for field in FIELDS}
    fields["eligibility_conditions"] = [{
        "item_status": "present", "paragraph_index": 0, "evidence_quote": QUOTE,
        "source_value": QUOTE,
        "normalized_value": {"subject": "Applicants", "attribute": "enrolment",
                             "comparator": "required", "value": "enrolled"},
        "review_reasons": [], "review_note": None,
    }]
    normalized = normalize_extraction({"fields": fields}, adapted.document_input)
    validate_grounding(normalized, adapted.document_input)
    recovered = restore_extraction_sources(normalized, adapted)
    return adapted, normalized, recovered["fields"]["eligibility_conditions"][0]


@pytest.mark.parametrize(("kind", "hint"), [
    ("pdf", "페이지 상단"), ("scan", "페이지 상단"), ("jpg", "이미지 상단"),
    ("png", "이미지 상단"), ("hwp", None), ("docx", None),
])
def test_fixed_response_preserves_grounding_and_input_for_all_formats(kind, hint):
    adapted, normalized, item = fixed_response(build_common_document(parsed_source(kind, [10, 20, 80, 40])))
    location = dict(item["source_location"])
    wire = serialize_gemini_input(adapted.document_input, adapted=True, mode="compact")
    add_display_location_hints(adapted, [item])
    assert item["source_location"] == {**location, "locator_text": hint}
    assert item["evidence_quote"] == item["source_value"] == QUOTE
    assert serialize_gemini_input(adapted.document_input, adapted=True, mode="compact") == wire
    assert "locator_text" not in json.loads(wire)["paragraphs"][0].get("source_location", {})
    validate_grounding(normalized, adapted.document_input)
    if kind in {"hwp", "docx"}:
        assert location["cell"] == "A1:B2"
        assert location["paragraph_index"] == 0
    if kind in {"jpg", "png"}:
        assert location["image_region"] == {"x": 10, "y": 20, "width": 70, "height": 20, "unit": "pixel"}


@pytest.mark.parametrize(("box", "oriented", "hint"), [
    ([10, 0, 80, 100], True, "페이지 상단"),
    ([10, 100, 80, 200], True, "페이지 중단"),
    ([10, 200, 80, 300], True, "페이지 하단"),
    ([10, 90, 80, 110], True, None),
    ([10, 190, 80, 210], True, None),
    ([10, 20, 80, 40], False, None),
    ([10, 280, 80, 310], True, None),
    (None, True, None),
])
def test_pdf_only_labels_valid_orientation_and_whole_block_in_one_band(box, oriented, hint):
    adapted, _, item = fixed_response(build_common_document(parsed_source("pdf", box, oriented=oriented)))
    add_display_location_hints(adapted, [item])
    assert item["source_location"]["page"] == 1
    assert item["source_location"]["locator_text"] == hint


def test_repeated_pdf_blocks_do_not_receive_a_guessed_label():
    parsed = parsed_source("pdf", [10, 20, 80, 40])
    parsed["pages"][0]["blocks"].append({"text": QUOTE, "bbox": [10, 60, 80, 80], "source": "native"})
    adapted = adapt_extraction_input(build_common_document(parsed), document_id="repeat",
                                     config=ExtractionInputConfig(budget=10000, measure=len))
    location = adapted.document_input["paragraphs"][0]["source_location"]
    item = {"source_location": location, "evidence_quote": QUOTE}
    add_display_location_hints(adapted, [item])
    assert item["source_location"]["locator_text"] is None


def test_contiguous_quote_across_two_source_parts_keeps_page_only():
    common = build_common_document(parsed_source("scan", [10, 20, 80, 40]))
    span = common["elements"][0]["source_spans"][0]
    span["text_range"]["end"] = 10
    common["elements"][0]["source_spans"].append({
        **span,
        "text_range": {"start": 10, "end": len(QUOTE)},
        "position": {**span["position"], "region": {"x": 10, "y": 45, "width": 70, "height": 15}},
    })
    adapted, _, item = fixed_response(common)
    add_display_location_hints(adapted, [item])
    assert item["source_location"]["page"] == 1
    assert item["source_location"]["locator_text"] is None


@pytest.mark.parametrize("deployment", ["current", "deployed", "legacy"])
def test_hint_survives_each_success_contract(monkeypatch, tmp_path, deployment):
    from ai import analysis_execution
    from tests.test_analysis_execution import _file_metadata, _request_context

    parsed = parsed_source("pdf", [10, 20, 80, 40])
    source = tmp_path / "synthetic.pdf"
    source.write_bytes(b"%PDF-1.7 synthetic")
    monkeypatch.setattr(analysis_execution, "parse_document", lambda *args, **kwargs: parsed)

    def fixed_extract(adapted, *args, **kwargs):
        _, normalized, item = fixed_response(adapted._recovery_context["document"])
        normalized["fields"]["eligibility_conditions"] = [item]
        return normalized, {"attempts": 1, "model": "models/test"}

    monkeypatch.setattr(analysis_execution, "extract_information_with_metadata", fixed_extract)
    result = analysis_execution.execute_document_analysis(
        file_path=str(source), document_id="location-hints", request_context=_request_context(),
        file_metadata={**_file_metadata(), "original_filename": source.name, "detected_file_type": "pdf",
                       "declared_media_type": "application/pdf", "detected_media_type": "application/pdf"},
        system_instruction="synthetic", input_config=ExtractionInputConfig(budget=10000, measure=len),
        current_contract_enabled=deployment == "current", deployed_contract_enabled=deployment == "deployed",
    )
    assert result["status"] == "success"
    assert result["analysis_result"]["fields"]["eligibility_conditions"][0]["source_location"]["locator_text"] == "페이지 상단"
