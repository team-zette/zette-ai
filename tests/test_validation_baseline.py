"""V1 기준선·검증 라벨 동결의 공개 합성 회귀 테스트."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from evaluation import validation_baseline
from evaluation.validation_baseline import (
    ARTIFACT_NAMES,
    ValidationArtifactError,
    freeze_validation_label_manifest,
    load_v1_baseline_bundle,
    validate_frozen_validation_label_manifest,
    validate_validation_label,
    write_v1_baseline_bundle,
)


@pytest.fixture(autouse=True)
def private_evaluation_root(monkeypatch, tmp_path: Path) -> Path:
    root = tmp_path / "evaluation"
    monkeypatch.setattr(validation_baseline, "EVALUATION_DIR", root)
    return root


def _capture() -> dict:
    return {
        "model_id": "synthetic/not-a-live-model",
        "execution_settings": {"temperature": 0, "max_output_tokens": 1024},
        "prompt": {"version": "synthetic-v1", "text": "합성 프롬프트"},
        "preprocessing_version": "synthetic-preprocessing-v1",
        "rule_version": "synthetic-rules-v1",
        "analysis_version": "synthetic-analysis-v1",
        "contract_schema_version": "synthetic-contract-v1",
        "result_schema_version": "synthetic-result-v1",
    }


def _artifacts() -> dict:
    return {
        "raw_model_response": {"text": "합성 모델 응답"},
        "pre_validation_merged_result": {"fields": {}},
        "source_restoration_trace": {"restored": []},
        "date_candidates": [{"candidate_id": "SYN-DATE-001"}],
        "merge_trace": [{"item_id": "SYN-001", "decision": "synthetic"}],
    }


def _label(document_id: str = "SYN-VALIDATION-01") -> dict:
    return {
        "schema_version": "1.0.0",
        "artifact_kind": "validation_expectations",
        "document": {
            "document_id": document_id,
            "source_sha256": "a" * 64,
            "source_classification": "synthetic",
            "user_upload": False,
        },
        "items": [{
            "field_name": "periods",
            "item_id": "PER-001",
            "source_truth_status": "verified_original",
            "supported_value": True,
            "expected_validation_decision": "accept",
            "expected_review_required": False,
            "expected_date_conflict": False,
        }],
    }


def test_synthetic_example_labels_follow_public_schema():
    path = Path("evaluation/examples/validation_scenarios.json")
    fixture = json.loads(path.read_text(encoding="utf-8"))
    assert fixture["synthetic"] is True
    for label in fixture["labels"]:
        validate_validation_label(label)


def test_bundle_preserves_all_v1_replay_artifacts_without_source_copy(private_evaluation_root: Path):
    root = private_evaluation_root / "validation_baselines"
    manifest_path = write_v1_baseline_bundle(
        root,
        document_id="SYN-VALIDATION-01",
        source_sha256="a" * 64,
        capture=_capture(),
        artifacts=_artifacts(),
        source_classification="synthetic",
    )
    manifest = load_v1_baseline_bundle(manifest_path)
    assert set(manifest["artifacts"]) == set(ARTIFACT_NAMES)
    assert manifest["document"]["user_upload"] is False
    assert manifest["document"]["source_owner"] == "evaluation"
    assert not list((root / "SYN-VALIDATION-01").glob("*.pdf"))


def test_bundle_rejects_user_upload_and_missing_replay_information(private_evaluation_root: Path):
    root = private_evaluation_root / "validation_baselines"
    with pytest.raises(ValidationArtifactError, match="사용자 업로드"):
        write_v1_baseline_bundle(
            root,
            document_id="SYN-VALIDATION-01",
            source_sha256="a" * 64,
            capture=_capture(),
            artifacts=_artifacts(),
            source_classification="user_upload",
        )

    capture = _capture()
    del capture["prompt"]
    with pytest.raises(ValidationArtifactError, match="capture.prompt"):
        write_v1_baseline_bundle(
            root,
            document_id="SYN-VALIDATION-02",
            source_sha256="a" * 64,
            capture=capture,
            artifacts=_artifacts(),
            source_classification="synthetic",
        )


def test_freeze_detects_label_or_baseline_change(private_evaluation_root: Path):
    baseline_root = private_evaluation_root / "validation_baselines"
    label_root = private_evaluation_root / "labels" / "validation"
    write_v1_baseline_bundle(
        baseline_root,
        document_id="SYN-VALIDATION-01",
        source_sha256="a" * 64,
        capture=_capture(),
        artifacts=_artifacts(),
        source_classification="synthetic",
    )
    label_root.mkdir(parents=True)
    label_path = label_root / "SYN-VALIDATION-01_validation.json"
    label_path.write_text(json.dumps(_label(), ensure_ascii=False), encoding="utf-8")
    frozen = freeze_validation_label_manifest(
        label_root,
        baseline_root,
        created_at="2026-11-25T00:00:00+00:00",
    )
    validate_frozen_validation_label_manifest(frozen, baseline_root)

    changed = _label()
    changed["items"][0]["expected_review_required"] = True
    label_path.write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValidationArtifactError, match="SHA-256"):
        validate_frozen_validation_label_manifest(frozen, baseline_root)


def test_expectation_label_rejects_duplicate_items_and_accept_review_conflict():
    label = _label()
    duplicate = copy.deepcopy(label["items"][0])
    label["items"].append(duplicate)
    with pytest.raises(ValidationArtifactError, match="중복"):
        validate_validation_label(label)

    label = _label()
    label["items"][0]["expected_review_required"] = True
    with pytest.raises(ValidationArtifactError, match="accept"):
        validate_validation_label(label)


def test_private_root_rejects_same_named_external_directory(tmp_path: Path):
    external = tmp_path / "outside" / "validation_baselines"
    with pytest.raises(ValidationArtifactError, match="evaluation/validation_baselines"):
        write_v1_baseline_bundle(
            external,
            document_id="SYN-VALIDATION-01",
            source_sha256="a" * 64,
            capture=_capture(),
            artifacts=_artifacts(),
            source_classification="synthetic",
        )
    assert not external.exists()


@pytest.mark.parametrize("document_id", ["..", "nested/item", r"nested\item"])
def test_bundle_rejects_document_id_path_traversal(
    private_evaluation_root: Path,
    document_id: str,
):
    with pytest.raises(ValidationArtifactError, match="경로 구분자"):
        write_v1_baseline_bundle(
            private_evaluation_root / "validation_baselines",
            document_id=document_id,
            source_sha256="a" * 64,
            capture=_capture(),
            artifacts=_artifacts(),
            source_classification="synthetic",
        )


def test_private_root_rejects_symlink_and_existing_bundle(
    private_evaluation_root: Path,
    tmp_path: Path,
):
    real_root = private_evaluation_root / "validation_baselines"
    write_v1_baseline_bundle(
        real_root,
        document_id="SYN-VALIDATION-01",
        source_sha256="a" * 64,
        capture=_capture(),
        artifacts=_artifacts(),
        source_classification="synthetic",
    )
    with pytest.raises(ValidationArtifactError, match="덮어쓸"):
        write_v1_baseline_bundle(
            real_root,
            document_id="SYN-VALIDATION-01",
            source_sha256="a" * 64,
            capture=_capture(),
            artifacts=_artifacts(),
            source_classification="synthetic",
        )

    linked_evaluation = tmp_path / "linked-evaluation"
    linked_evaluation.symlink_to(private_evaluation_root, target_is_directory=True)
    with pytest.raises(ValidationArtifactError, match="역할 디렉터리"):
        write_v1_baseline_bundle(
            linked_evaluation / "validation_baselines",
            document_id="SYN-VALIDATION-02",
            source_sha256="a" * 64,
            capture=_capture(),
            artifacts=_artifacts(),
            source_classification="synthetic",
        )


def test_freeze_rejects_dangling_manifest_symlink(
    private_evaluation_root: Path,
    tmp_path: Path,
):
    baseline_root = private_evaluation_root / "validation_baselines"
    label_root = private_evaluation_root / "labels" / "validation"
    write_v1_baseline_bundle(
        baseline_root,
        document_id="SYN-VALIDATION-01",
        source_sha256="a" * 64,
        capture=_capture(),
        artifacts=_artifacts(),
        source_classification="synthetic",
    )
    label_root.mkdir(parents=True)
    (label_root / "SYN-VALIDATION-01_validation.json").write_text(
        json.dumps(_label(), ensure_ascii=False),
        encoding="utf-8",
    )
    external_target = tmp_path / "outside" / "manifest.json"
    (label_root / "validation_label_manifest.json").symlink_to(external_target)

    with pytest.raises(ValidationArtifactError, match="심볼릭 링크"):
        freeze_validation_label_manifest(label_root, baseline_root)
    assert not external_target.exists()
