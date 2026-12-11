"""공개 합성 입력만으로 파생 정답·범위 승인·변조 방지를 검증한다."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from evaluation import pilot_dataset as pilot
from evaluation.execution import EvaluationDocument, EvaluationExecutionError, file_digest

FIXTURE = Path(__file__).resolve().parents[1] / "evaluation/examples/synthetic_example.json"


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def synthetic_workspace(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    labels = root / "evaluation/labels/ground_truth"
    reports = root / "evaluation/validation_reports"
    for name, value in (("ROOT", root), ("LABEL_ROOT", labels), ("REPORT_ROOT", reports),
                        ("APPROVED_PATCHES", set()), ("S01_PATCHES", set()),
                        ("EXCLUSIONS", {}), ("COVERAGE_CONTROLS", [])):
        monkeypatch.setattr(pilot, name, value)
    reviews = []
    for n in range(13):
        document_id = f"T{n + 1:02}"
        label = json.loads(FIXTURE.read_text())
        # 합성10항목에 독립 자격조건15개를 더해 고정 총325항목을 만든다.
        eligibility = label["fields"]["eligibility_conditions"]
        for index in range(2, 17):
            item = deepcopy(eligibility[0])
            item["item_id"] = f"EL-{index:03}"
            item["normalized_value"]["attribute"] = f"합성조건{index}"
            eligibility.append(item)
        source = root / "evaluation/documents/originals" / f"{document_id}.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(f"합성 원본 {document_id}")
        label["document"].update(document_id=document_id, local_file=source.relative_to(root).as_posix(),
                                 sha256=file_digest(source))
        label_path = labels / f"{document_id}_answer.json"
        write(label_path, label)
        items = [{"item_id": item["item_id"], "field_name": field, "original_item": deepcopy(item),
                  "decision": "approved", "exclude": False, "corrected_item": None,
                  "scope": f"scope:{item['item_id']}", "reviewer": "합성 검수자",
                  "reviewed_at": "2026-12-11"}
                 for field, values in label["fields"].items() for item in values]
        reviews.append({"document_id": document_id, "source_sha256": file_digest(source),
                        "label_sha256": file_digest(label_path),
                        "status": "confirmed" if n == 3 else "pending", "items": items})
    bundle = labels / "bundle.json"
    write(bundle, {"reviews": reviews})
    readiness = reports / "readiness.json"
    write(readiness, {"baseline_bundle_sha256": file_digest(bundle), "batch_patch_proposals": []})
    hashes = {p: file_digest(p) for p in labels.glob("*.json")}
    return root, labels, readiness, bundle, hashes


def build(tmp_path, monkeypatch, policy="apply"):
    root, labels, readiness, bundle, hashes = synthetic_workspace(tmp_path, monkeypatch)
    manifest_path = pilot.build_pilot_dataset(
        output_dir=labels / "derived-v1", approval_reference="합성 명시적 파일럿 범위 승인",
        s01_policy=policy, readiness_path=readiness, bundle_path=bundle, version="synthetic-v1")
    manifest = json.loads(manifest_path.read_text())
    row = manifest["documents"][0]
    document = EvaluationDocument(document_id=row["document_id"],
                                  source_path=root / row["source_file"], source_sha256=row["source_sha256"],
                                  label_path=root / row["label_file"], dataset_version="synthetic-v1",
                                  split="development")
    return manifest_path, manifest, document, hashes


def test_builder_preserves_original_records_and_separates_scoped_approval(tmp_path, monkeypatch):
    path, manifest, document, hashes = build(tmp_path, monkeypatch)
    assert manifest["quality_item_count"] == manifest["original_item_count"] == 325
    assert manifest["documents"][3]["original_document_status"] == "confirmed"
    assert manifest["documents"][0]["original_document_status"] == "pending"
    evidence = pilot.require_pilot_document(document, path)
    assert evidence["full_document_confirmation"] is False
    assert evidence["quality_item_count"] == 25
    for original, sha in hashes.items():
        assert file_digest(original) == sha
    with pytest.raises(EvaluationExecutionError, match="덮어쓸"):
        pilot.build_pilot_dataset(output_dir=path.parent, approval_reference="합성 승인")


@pytest.mark.parametrize("change", ["source", "label", "baseline", "scope", "denominator", "readiness"])
def test_gate_rejects_tampering(tmp_path, monkeypatch, change):
    path, manifest, document, _ = build(tmp_path, monkeypatch)
    root = pilot.ROOT
    if change in {"source", "label"}:
        target = document.source_path if change == "source" else document.label_path
        target.write_text(target.read_text() + " ")
    elif change == "baseline":
        target = root / manifest["baseline_bundle_file"]
        target.write_text(target.read_text() + " ")
    elif change == "readiness":
        target = root / manifest["readiness_file"]
        target.write_text(target.read_text() + " ")
    elif change == "scope":
        manifest["documents"][0]["excluded_items"] = {"EL-001": "허위 제외"}
        write(path, manifest)
    else:
        manifest["documents"][0]["quality_field_counts"]["eligibility_conditions"] -= 1
        manifest["quality_item_count"] -= 1
        write(path, manifest)
    with pytest.raises(EvaluationExecutionError):
        pilot.require_pilot_document(document, path)


def test_prepared_unresolved_scope_is_not_executable(tmp_path, monkeypatch):
    path, manifest, document, _ = build(tmp_path, monkeypatch, "pending")
    assert manifest["status"] == "prepared"
    with pytest.raises(EvaluationExecutionError, match="범위 승인"):
        pilot.require_pilot_document(document, path)


def test_exclusion_closure_preserves_alternatives_and_dependents():
    fields = {"required_actions": [
        {"item_id": "ACT-001", "normalized_value": {"dependency_item_ids": ["DOC-001"]}},
        {"item_id": "ACT-002", "normalized_value": {"dependency_item_ids": ["ACT-001"]}},
    ], "required_documents": [
        {"item_id": "DOC-001", "normalized_value": {"alternative_group_id": "group"}},
        {"item_id": "DOC-002", "normalized_value": {"alternative_group_id": "group"}},
    ]}
    original = deepcopy(fields)
    excluded = pilot._excluded_closure(fields, {"DOC-001": "합성 미확정"})
    assert set(excluded) == {"DOC-001", "DOC-002", "ACT-001", "ACT-002"}
    assert fields == original


def test_materialize_checks_review_before_values_and_unresolved_decisions():
    label = json.loads(FIXTURE.read_text())
    items = [{"item_id": item["item_id"], "field_name": field, "original_item": deepcopy(item),
              "decision": "approved", "exclude": False, "scope": f"scope:{item['item_id']}",
              "reviewer": "합성 검수자", "reviewed_at": "2026-12-11"}
             for field, values in label["fields"].items() for item in values]
    review = {"items": items}
    result, _ = pilot._materialize(label, review, [])
    assert result == label
    items[0]["decision"] = "deferred"
    with pytest.raises(EvaluationExecutionError, match="미검수"):
        pilot._materialize(label, review, [])
    before = deepcopy(items[0]["original_item"])
    after = deepcopy(before)
    after["normalized_value"]["value"] = "합성 정정값"
    patch = {"before": before, "after": after}
    result, _ = pilot._materialize(label, review, [patch])
    assert result["fields"][items[0]["field_name"]][0] == after
    assert label["fields"][items[0]["field_name"]][0] == before
    patch["before"]["source_value"] = "잘못된 기존 값"
    with pytest.raises(EvaluationExecutionError, match="전후값"):
        pilot._materialize(label, review, [patch])
