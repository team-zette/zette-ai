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
