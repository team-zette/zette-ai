"""실제 문서 검증기의 공개 출력과 누락·손상 검출을 합성 입력으로 검사한다."""
import csv
import json

import pytest
from docx import Document

from parser.document_parser import parse_document
from preprocessing import preprocess_document, chunk_document

from evaluation.validators import validate_preprocessing as validator


def parsed(text="합성 비공개표시 가\r\n끝"):
    return {"status": "success", "file_type": "hwp", "result": {"blocks": [
        {"text": text, "location": "Section0/paragraph_1"}]}}


def test_report_is_aggregate_only():
    report = validator.compare_parsed(parsed(), "synthetic")
    assert report["status"] == "passed"
    assert report["cleaned_chars"] < report["raw_chars"]
    assert report["body_parts"] == 1
    assert "합성 비공개표시" not in json.dumps(report, ensure_ascii=False)


@pytest.mark.parametrize("text", ["", "합성 깨진 � 문자"])
def test_empty_and_broken_docx_end_to_end(tmp_path, text):
    path = tmp_path / "synthetic.docx"
    document = Document()
    document.add_paragraph(text)
    document.save(path)
    source = parse_document(str(path))
    cleaned = preprocess_document(source, document_id="synthetic")
    result = chunk_document(cleaned, budget=2000, measure=len)
    if not text:
        assert source["status"] == "failure"
        assert source["error"]["reason"] == "NO_TEXT_FOUND"
        assert result == cleaned == source
    else:
        assert cleaned["views"][0]["output"]["issues"]
        assert result["chunking"]["chunks"][0]["text"] == text
        assert validator.compare_parsed(source, "synthetic")["status"] == "passed"


def test_oversized_unverified_text_is_accounted_as_deferred():
    report = validator.compare_parsed(parsed("가" * 2100), "synthetic")
    assert report["deferred"] == 1
    assert report["deferred_chars"] == 2100
    assert report["chunks"] == 0


def test_validator_detects_missing_body(monkeypatch):
    original = validator.chunk_document

    def remove_body(*args, **kwargs):
        result = original(*args, **kwargs)
        result["chunking"]["chunks"] = []
        return result

    monkeypatch.setattr(validator, "chunk_document", remove_body)
    with pytest.raises(ValueError, match="coverage_incomplete"):
        validator.compare_parsed(parsed(), "synthetic")


def test_validator_rejects_unavailable_location():
    source = parsed()
    source["result"]["blocks"][0]["location"] = "unconfirmed"
    with pytest.raises(ValueError, match="location_unavailable"):
        validator.compare_parsed(source, "synthetic")


@pytest.mark.parametrize("damage", ["hwp_paragraph", "pdf_page", "pdf_region", "image_region",
                                  "docx_parent", "docx_paragraph", "docx_table", "docx_grid", "docx_cell"])
def test_validator_rejects_adapter_position_errors(tmp_path, monkeypatch, damage):
    if damage.startswith("docx"):
        document = Document()
        document.add_table(rows=1, cols=2).cell(0, 0).text = "합성 표"
        path = tmp_path / "synthetic.docx"
        document.save(path)
        source = parse_document(str(path))
    elif damage.startswith(("pdf", "image")):
        pdf = damage.startswith("pdf")
        part = {"page": 1, "coordinate_system": {"width": 100, "height": 200,
                "unit": "point" if pdf else "pixel", "space": "unrotated_page" if pdf else "original_image"},
                "blocks": [{"text": "합성 본문", "bbox": [10, 20, 50, 40], "source": "native"}]}
        source = {"status": "success", "file_type": "pdf" if pdf else "image"}
        source.update({"pages": [part]} if pdf else {"result": part})
    else:
        source = parsed()
    original = validator.build_common_document

    def corrupt_position(value):
        result = original(value)
        element = result["elements"][0]
        if damage == "docx_parent":
            element = next(e for e in result["elements"] if e["kind"] == "cell")
            element["parent_id"] = None
        elif damage in {"docx_grid", "docx_cell"}:
            element = next(e for e in result["elements"] if e["kind"] == "cell")
            if damage == "docx_grid":
                element["grid"]["row"] = 999
            else:
                element["source_spans"][0]["position"]["cell"] = "Z999"
        else:
            if damage == "docx_paragraph":
                element = next(e for e in result["elements"] if e["kind"] == "paragraph")
            position = element["source_spans"][0]["position"]
            if damage.endswith("region"):
                position["region"]["x"] += 1
            else:
                field = "page" if damage == "pdf_page" else "table_index" if damage == "docx_table" else "paragraph_index"
                position[field] = 999
        return result

    monkeypatch.setattr(validator, "build_common_document", corrupt_position)
    with pytest.raises(ValueError, match="parser_"):
        validator.compare_parsed(source, "synthetic")


def test_missing_private_files_fail_without_path_disclosure(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "evaluation" / "documents"
    directory.mkdir(parents=True)
    with (directory / "document_registry.csv").open("w") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "local_file", "sha256"])
        writer.writeheader()
        for key in validator.DOCUMENT_IDS:
            writer.writerow({"id": key, "local_file": "private-secret-name.hwp", "sha256": "missing"})
    monkeypatch.setattr(validator, "ROOT", tmp_path)
    assert validator.main() == 1
    output = capsys.readouterr().out
    assert "private-secret-name" not in output
    assert all(r["status"] == "failed" for r in json.loads(output)["documents"])


def evidence_label(quote="합성 원문", **location):
    return {"fields": {"eligibility_conditions": [{
        "evidence_quote": quote,
        "source_location": {"locator_type": "document_text", "section": "Section0",
                            "paragraph_index": 0, **location},
    }]}}


@pytest.mark.parametrize("quote, location, category", [
    ("합성 원문", {}, "quote_at_locator"),
    ("합성 원문", {"paragraph_index": 20}, "quote_elsewhere"),
    ("합성 원문", {"section": None}, "quote_without_checkable_locator"),
    ("다른 합성 인용", {}, "quote_not_found"),
    ("외부 합성 인용", {"locator_type": "web_context"}, "external_context"),
    (None, {}, "no_quote"),
])
def test_label_evidence_categories_are_diagnostics_without_quotes(quote, location, category):
    report = validator.audit_label_evidence(parsed("합성  원문"), evidence_label(quote, **location))
    assert report["categories"] == {category: 1}
    assert report["items"] == 1
    assert report["ocr_cer"] is None
    assert report["human_review_status"] == "unconfirmed"
    assert "합성" not in json.dumps(report, ensure_ascii=False)


def test_label_evidence_parse_failure_keeps_items_in_denominator():
    result = validator.audit_label_evidence({"status": "failure"}, evidence_label())
    assert result["items"] == 1
    assert result["categories"] == {"parse_failed": 1}


def test_label_evidence_resolves_docx_cell_parent(tmp_path):
    document = Document()
    document.add_table(rows=1, cols=2).cell(0, 1).text = "합성 원문"
    path = tmp_path / "synthetic.docx"
    document.save(path)
    source = parse_document(str(path))
    label = evidence_label(locator_type="document_table", table_index=0, cell="B1", paragraph_index=None)
    assert validator.audit_label_evidence(source, label)["categories"] == {"quote_at_locator": 1}
    label["fields"]["eligibility_conditions"][0]["source_location"]["cell"] = "A1"
    assert validator.audit_label_evidence(source, label)["categories"] == {"quote_elsewhere": 1}


def test_label_evidence_resolves_merged_docx_cell_ranges(tmp_path):
    document = Document()
    table = document.add_table(rows=1, cols=3)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "합성 원문"
    path = tmp_path / "merged.docx"
    document.save(path)
    source = parse_document(str(path))
    for address in ("A1", "B1", "A1:B1"):
        label = evidence_label(locator_type="docx_table_cell", table_index=0,
                               cell=address, paragraph_index=None)
        assert validator.audit_label_evidence(source, label)["categories"] == {"quote_at_locator": 1}
    label["fields"]["eligibility_conditions"][0]["source_location"]["cell"] = "C1"
    assert validator.audit_label_evidence(source, label)["categories"] == {"quote_elsewhere": 1}


@pytest.mark.parametrize("unit", ["pixel", "percent"])
def test_label_evidence_image_center_region(unit):
    source = {"status": "success", "file_type": "image", "result": {
        "coordinate_system": {"width": 100, "height": 200, "unit": "pixel", "space": "original_image"},
        "blocks": [{"text": "합성 원문", "bbox": [10, 20, 50, 40]}],
    }}
    region = {"x": 0, "y": 0, "width": 100, "height": 200 if unit == "pixel" else 100, "unit": unit}
    label = evidence_label(locator_type="image_region", image_region=region)
    assert validator.audit_label_evidence(source, label)["categories"] == {"quote_at_locator": 1}
    region["x"] = 90
    assert validator.audit_label_evidence(source, label)["categories"] == {"quote_elsewhere": 1}


def test_private_file_rejects_symlink_and_escape(tmp_path):
    root = tmp_path / "originals"
    root.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    link = root / "source.json"
    link.symlink_to(outside)
    with pytest.raises(ValueError, match="unsafe_private_path"):
        validator._private_file(link, root)
    with pytest.raises(ValueError, match="unsafe_private_path"):
        validator._private_file(outside, root)


def test_duplicate_registry_ids_are_not_silently_deduplicated(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "evaluation/documents"
    directory.mkdir(parents=True)
    with (directory / "document_registry.csv").open("w") as file:
        file.write("id,local_file,sha256\nS01,first,unknown\nS01,second,unknown\n")
    monkeypatch.setattr(validator, "ROOT", tmp_path)
    assert validator.main(["--all-documents"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["error_type"] == "duplicate_registry_id"
    assert result["registry_rows"] == 2
