"""등록표 그룹 누출·확장 검증의 공개 합성 회귀 사례."""

from copy import deepcopy
import csv
import hashlib
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evaluation/validators"))
import validate_dataset as validator


def row(key, **overrides):
    return {
        "id": key, "sha256": hashlib.sha256(key.encode()).hexdigest(),
        "source_page_url": f"https://example.com/notice?id={key}",
        "source_group_id": key, "template_group_id": "",
        "split": "development", "relationship_review_status": "confirmed",
        "split_history_status": "frozen_before_labels", **overrides,
    }


@pytest.mark.parametrize("relation", ["source_group_id", "template_group_id", "sha256", "source_page_url"])
def test_related_documents_in_different_splits_are_rejected(relation):
    first = row("A")
    second = row("B", split="validation", **{relation: first[relation] or "same_template"})
    if relation == "template_group_id":
        first[relation] = "same_template"
    report = validator.audit_group_splits([first, second])
    assert report["errors"] == ["group_split_leakage:A,B"]
    assert not report["independent_split_verified"]


def test_relationships_are_transitive_and_url_query_order_is_ignored():
    rows = [row("A", source_page_url="https://example.com/notice?a=1&b=2"),
            row("B", source_page_url="https://example.com/notice?b=2&a=1", source_group_id="shared"),
            row("C", source_group_id="shared", split="locked")]
    report = validator.audit_group_splits(rows)
    assert report["connected_groups"] == 1
    assert report["errors"] == ["group_split_leakage:A,B,C"]


def test_same_post_with_different_navigation_arguments_cannot_cross_splits():
    first = row("A", source_page_url="https://example.com/view?articleNo=123&pageIndex=1")
    second = row("B", split="validation",
                 source_page_url="https://example.com/view?pageIndex=2&articleNo=123&utm_source=test")
    assert validator.audit_group_splits([first, second])["errors"] == ["group_split_leakage:A,B"]
    second["source_page_url"] = "https://example.com/view?articleNo=124&pageIndex=2"
    assert not validator.audit_group_splits([first, second])["errors"]


def test_same_split_is_valid_but_unknown_groups_or_late_freeze_remain_pending():
    assert validator.audit_group_splits([row("A"), row("B")])["independent_split_verified"]
    for field, value in (("relationship_review_status", "pending"),
                         ("split", "unconfirmed"), ("source_group_id", ""),
                         ("split_history_status", "not_frozen_before_label_audit")):
        report = validator.audit_group_splits([row("A", **{field: value})])
        assert not report["errors"]
        assert report["pending_document_ids"] == ["A"]
        assert not report["independent_split_verified"]


def configure_expanded_dataset(tmp_path, monkeypatch):
    evaluation = tmp_path / "evaluation"
    labels = evaluation / "labels/ground_truth"
    originals = evaluation / "documents/originals"
    labels.mkdir(parents=True)
    originals.mkdir(parents=True)
    example = json.loads((ROOT / "evaluation/examples/synthetic_example.json").read_text())
    examples = evaluation / "examples"
    examples.mkdir()
    (examples / "synthetic_example.json").write_text(json.dumps(example))
    rows = []
    for n in range(13):
        key = f"SYNTHETIC{n:02d}"
        source = originals / f"{key}.txt"
        source.write_text("공개 합성 원문")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        label = deepcopy(example)
        label["document"].update(document_id=key, local_file=source.relative_to(tmp_path).as_posix(), sha256=digest)
        (labels / f"{key}_answer.json").write_text(json.dumps(label))
        rows.append(row(key, sha256=digest, local_file=source.relative_to(evaluation / "documents").as_posix(),
                        split="unconfirmed", human_review_status="unconfirmed"))
    registry = evaluation / "documents/document_registry.csv"
    with registry.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    for name, value in {"ROOT": tmp_path, "EVALUATION_DIR": evaluation,
                        "LABELS": labels, "REGISTRY": registry,
                        "MANIFEST": evaluation / "labels/label_manifest.csv"}.items():
        monkeypatch.setattr(validator, name, value)
    return evaluation


def test_expansion_is_explicit_and_manifest_preserves_review_state(tmp_path, monkeypatch):
    evaluation = configure_expanded_dataset(tmp_path, monkeypatch)
    with pytest.raises(SystemExit):
        validator.main()
    validator.main(["--allow-expansion"])
    with (evaluation / "labels/label_manifest.csv").open() as file:
        manifest = list(csv.DictReader(file))
    assert len(manifest) == 13
    assert sum(int(r["total_items"]) for r in manifest) == 130
    assert all(r["human_review_status"] == r["split"] == "unconfirmed" for r in manifest)


def test_expanded_dataset_rejects_missing_label_and_original_hash_change(tmp_path, monkeypatch):
    evaluation = configure_expanded_dataset(tmp_path, monkeypatch)
    source = evaluation / "documents/originals/SYNTHETIC00.txt"
    source.write_text("변경된 공개 합성 원문")
    with pytest.raises(AssertionError, match="SHA-256"):
        validator.main(["--allow-expansion"])
