"""V1/V2 검증 효과 지표의 공개 합성 회귀 테스트."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from evaluation import validation_baseline
from evaluation.validation_baseline import (
    ARTIFACT_NAMES,
    freeze_validation_label_manifest,
    write_v1_baseline_bundle,
)
from evaluation.validation_effect import (
    ValidationEffectError,
    evaluate_validation_effect,
    prepare_actual_validation_effect_inputs,
)


SOURCE_A = "a" * 64
SOURCE_B = "b" * 64


@pytest.fixture(autouse=True)
def private_evaluation_root(monkeypatch, tmp_path: Path) -> Path:
    root = tmp_path / "evaluation"
    monkeypatch.setattr(validation_baseline, "EVALUATION_DIR", root)
    return root


def _label(
    document_id: str,
    source_sha256: str,
    items: list[dict],
    *,
    source_classification: str = "synthetic",
) -> dict:
    return {
        "schema_version": "1.0.0",
        "artifact_kind": "validation_expectations",
        "document": {
            "document_id": document_id,
            "source_sha256": source_sha256,
            "source_classification": source_classification,
            "user_upload": False,
        },
        "items": items,
    }


def _label_item(
    item_id: str,
    *,
    supported_value: bool = True,
    decision: str = "accept",
    review_required: bool = False,
    date_conflict: bool = False,
) -> dict:
    return {
        "field_name": "periods",
        "item_id": item_id,
        "source_truth_status": "verified_original",
        "supported_value": supported_value,
        "expected_validation_decision": decision,
        "expected_review_required": review_required,
        "expected_date_conflict": date_conflict,
    }


def _item(
    item_id: str,
    *,
    decision: str = "accept",
    review_required: bool = False,
    date_conflict: bool = False,
    value_state: str = "present",
) -> dict:
    return {
        "field_name": "periods",
        "item_id": item_id,
        "validation_decision": decision,
        "review_required": review_required,
        "date_conflict": date_conflict,
        "value_state": value_state,
    }


def _outcome(
    document_id: str,
    source_sha256: str,
    items: list[dict],
    *,
    status: str = "success",
) -> dict:
    return {
        "document_id": document_id,
        "source_sha256": source_sha256,
        "status": status,
        "items": items,
    }


def _complete_synthetic_inputs() -> tuple[list[dict], list[dict], list[dict]]:
    labels = [
        _label(
            "SYN-A",
            SOURCE_A,
            [
                _label_item("NORMAL"),
                _label_item("UNSUPPORTED", supported_value=False, decision="reject"),
                _label_item(
                    "DATE-CONFLICT",
                    decision="review",
                    review_required=True,
                    date_conflict=True,
                ),
                _label_item("DOWNGRADED"),
            ],
        ),
        _label("SYN-B", SOURCE_B, [_label_item("REJECTED-DOCUMENT")]),
    ]
    v1 = [
        _outcome(
            "SYN-A",
            SOURCE_A,
            [
                _item("NORMAL"),
                _item("UNSUPPORTED", decision="reject"),
                _item("DATE-CONFLICT", decision="review", review_required=True, date_conflict=True),
                _item("DOWNGRADED"),
            ],
        ),
        _outcome("SYN-B", SOURCE_B, [_item("REJECTED-DOCUMENT")]),
    ]
    v2 = [
        _outcome(
            "SYN-A",
            SOURCE_A,
            [
                # 값은 유지되어 단순 검토 표시는 M3 손실이 아니다.
                _item("NORMAL", decision="review", review_required=True),
                _item("UNSUPPORTED", decision="reject"),
                _item("DATE-CONFLICT", decision="review", review_required=True, date_conflict=True),
                _item(
                    "DOWNGRADED",
                    decision="review",
                    review_required=True,
                    value_state="insufficient_evidence",
                ),
            ],
        ),
        _outcome("SYN-B", SOURCE_B, [], status="failure"),
    ]
    return labels, v1, v2


def test_synthetic_measurement_separates_all_six_metrics():
    labels, v1, v2 = _complete_synthetic_inputs()

    report = evaluate_validation_effect(
        evaluation_origin="synthetic",
        labels=labels,
        v1_outcomes=v1,
        v2_outcomes=v2,
    )

    assert report["evaluation_origin"] == "synthetic"
    assert report["measurement_purpose"] == "synthetic_behavior_and_contract_verification"
    assert report["performance_threshold"] is None
    assert set(report["metrics"]) == {"M1", "M2", "M3", "M4", "M5", "M6"}

    # M1은 비지원 후보 탐지, M2는 정상 후보의 판정 오검출만 센다.
    assert report["metrics"]["M1"]["numerator"] == 1
    assert report["metrics"]["M1"]["denominator"] == 1
    assert report["metrics"]["M2"]["numerator"] == 2
    assert report["metrics"]["M2"]["denominator"] == 2
    assert report["metrics"]["M2"]["excluded_v2_failed_document_candidates"] == 1

    # M3의 분모는 양쪽 성공 문서의 V1 지원 값이고, M4는 모든 V1 지원 값이다.
    assert report["metrics"]["M3"]["numerator"] == 1
    assert report["metrics"]["M3"]["denominator"] == 3
    assert report["metrics"]["M4"]["numerator"] == 1
    assert report["metrics"]["M4"]["denominator"] == 4
    rejected_document = next(
        link for link in report["document_links"] if link["document_id"] == "SYN-B"
    )
    assert rejected_document["validation_decision_exclusion_reason"] == "v2_document_failure"

    date_metric = report["metrics"]["M5"]
    assert date_metric["confusion_matrix"] == {
        "true_positive": 1,
        "false_positive": 0,
        "false_negative": 0,
    }
    assert date_metric["precision"]["value"] == 1.0
    assert date_metric["recall"]["value"] == 1.0

    review_metric = report["metrics"]["M6"]
    assert review_metric["confusion_matrix"] == {
        "true_positive": 1,
        "false_positive": 2,
        "false_negative": 0,
    }
    assert review_metric["precision"]["value"] == pytest.approx(1 / 3)
    assert review_metric["recall"]["value"] == 1.0


def test_m2_counts_decision_mismatch_only_not_date_side_signal():
    labels = [_label("SYN-A", SOURCE_A, [_label_item("NORMAL")])]
    v1 = [_outcome("SYN-A", SOURCE_A, [_item("NORMAL")])]
    v2 = [_outcome("SYN-A", SOURCE_A, [_item("NORMAL", date_conflict=True)])]

    report = evaluate_validation_effect(
        evaluation_origin="synthetic",
        labels=labels,
        v1_outcomes=v1,
        v2_outcomes=v2,
    )

    assert report["metrics"]["M2"]["numerator"] == 0
    assert report["metrics"]["M2"]["denominator"] == 1
    assert report["metrics"]["M5"]["confusion_matrix"] == {
        "true_positive": 0,
        "false_positive": 1,
        "false_negative": 0,
    }


def test_zero_denominators_are_not_applicable_for_rate_precision_and_recall():
    labels = [_label("SYN-A", SOURCE_A, [_label_item("NORMAL")])]
    v1 = [_outcome("SYN-A", SOURCE_A, [_item("NORMAL")])]
    v2 = [_outcome("SYN-A", SOURCE_A, [_item("NORMAL")])]

    report = evaluate_validation_effect(
        evaluation_origin="synthetic",
        labels=labels,
        v1_outcomes=v1,
        v2_outcomes=v2,
    )

    assert report["metrics"]["M1"]["rate"] == {
        "status": "not_applicable", "value": None, "denominator": 0
    }
    assert report["metrics"]["M5"]["precision"]["status"] == "not_applicable"
    assert report["metrics"]["M5"]["recall"]["status"] == "not_applicable"
    assert report["metrics"]["M6"]["precision"]["status"] == "not_applicable"
    assert report["metrics"]["M6"]["recall"]["status"] == "not_applicable"


def test_v2_missing_success_item_is_loss_and_reported_as_contract_violation():
    labels, v1, v2 = _complete_synthetic_inputs()
    missing = copy.deepcopy(v2)
    missing[0]["items"].pop(0)
    report = evaluate_validation_effect(
        evaluation_origin="synthetic",
        labels=labels,
        v1_outcomes=v1,
        v2_outcomes=missing,
    )

    assert report["metrics"]["M3"]["numerator"] == 2
    assert report["metrics"]["M3"]["denominator"] == 3
    assert report["metrics"]["M3"]["loss_breakdown"]["missing_item"] == 1
    assert report["metrics"]["M4"]["numerator"] == 1
    assert report["outcome_contract_integrity"] == {
        "status": "violated",
        "violations": [{
            "version": "V2",
            "document_id": "SYN-A",
            "field_name": "periods",
            "item_id": "NORMAL",
            "code": "MISSING_REQUIRED_ITEM",
        }],
    }
    # 판정 지표는 존재하지 않는 항목에 판정을 만들어 넣지 않는다.
    assert report["metrics"]["M2"]["excluded_missing_success_items"] == 1
    assert report["metrics"]["M6"]["excluded_missing_success_items"] == 1


def test_v1_missing_success_item_still_rejects_invalid_baseline():
    labels, v1, v2 = _complete_synthetic_inputs()
    v1[0]["items"].pop()
    with pytest.raises(ValidationEffectError, match="정확히 한 번씩"):
        evaluate_validation_effect(
            evaluation_origin="synthetic",
            labels=labels,
            v1_outcomes=v1,
            v2_outcomes=v2,
        )


@pytest.mark.parametrize("value_state", ["not_found", "insufficient_evidence", "unverified"])
def test_m3_counts_each_explicit_loss_state_once(value_state):
    labels = [_label("SYN-A", SOURCE_A, [_label_item("NORMAL")])]
    v1 = [_outcome("SYN-A", SOURCE_A, [_item("NORMAL")])]
    v2 = [_outcome("SYN-A", SOURCE_A, [_item("NORMAL", value_state=value_state)])]

    report = evaluate_validation_effect(
        evaluation_origin="synthetic",
        labels=labels,
        v1_outcomes=v1,
        v2_outcomes=v2,
    )

    assert report["metrics"]["M3"]["numerator"] == 1
    assert report["metrics"]["M3"]["denominator"] == 1
    assert report["metrics"]["M3"]["loss_breakdown"][value_state] == 1
    assert report["metrics"]["M4"]["numerator"] == 0
    assert report["outcome_contract_integrity"]["status"] == "valid"


def test_document_failure_is_m4_only_and_has_no_missing_item_violation():
    labels = [_label("SYN-A", SOURCE_A, [_label_item("NORMAL")])]
    v1 = [_outcome("SYN-A", SOURCE_A, [_item("NORMAL")])]
    v2 = [_outcome("SYN-A", SOURCE_A, [], status="failure")]

    report = evaluate_validation_effect(
        evaluation_origin="synthetic",
        labels=labels,
        v1_outcomes=v1,
        v2_outcomes=v2,
    )

    assert report["metrics"]["M3"]["numerator"] == 0
    assert report["metrics"]["M3"]["denominator"] == 0
    assert report["metrics"]["M4"]["numerator"] == 1
    assert report["metrics"]["M4"]["denominator"] == 1
    assert report["outcome_contract_integrity"]["status"] == "valid"


def test_measurement_rejects_synthetic_actual_mix():
    labels, v1, v2 = _complete_synthetic_inputs()

    actual_label = copy.deepcopy(labels)
    actual_label[0]["document"]["source_classification"] = "internal_evaluation"
    with pytest.raises(ValidationEffectError, match="synthetic 평가는"):
        evaluate_validation_effect(
            evaluation_origin="synthetic",
            labels=actual_label,
            v1_outcomes=v1,
            v2_outcomes=v2,
        )


def _capture() -> dict:
    return {
        "model_id": "synthetic/not-a-live-model",
        "execution_settings": {"temperature": 0},
        "prompt": {"version": "v1", "text": "synthetic prompt"},
        "preprocessing_version": "v1",
        "rule_version": "v1",
        "analysis_version": "v1",
        "contract_schema_version": "v1",
        "result_schema_version": "v1",
    }


def _artifacts() -> dict:
    return {name: {"synthetic": name} for name in ARTIFACT_NAMES}


def test_actual_measurement_requires_and_rechecks_frozen_labels(
    private_evaluation_root: Path,
):
    baseline_root = private_evaluation_root / "validation_baselines"
    label_root = private_evaluation_root / "labels" / "validation"
    write_v1_baseline_bundle(
        baseline_root,
        document_id="INT-01",
        source_sha256=SOURCE_A,
        capture=_capture(),
        artifacts=_artifacts(),
    )
    label_root.mkdir(parents=True)
    label_path = label_root / "INT-01_validation.json"
    label_path.write_text(
        json.dumps(
            _label(
                "INT-01",
                SOURCE_A,
                [_label_item("ITEM")],
                source_classification="internal_evaluation",
            )
        ),
        encoding="utf-8",
    )
    frozen_manifest = freeze_validation_label_manifest(label_root, baseline_root)

    prepared = prepare_actual_validation_effect_inputs(frozen_manifest, baseline_root)
    assert prepared[0]["document"]["document_id"] == "INT-01"
    report = evaluate_validation_effect(
        evaluation_origin="actual",
        labels=None,
        v1_outcomes=[_outcome("INT-01", SOURCE_A, [_item("ITEM")])],
        v2_outcomes=[_outcome("INT-01", SOURCE_A, [_item("ITEM")])],
        frozen_label_manifest=frozen_manifest,
        baseline_root=baseline_root,
    )
    assert report["label_integrity"]["status"] == "frozen_manifest_verified"
    assert report["label_integrity"]["frozen_label_manifest_sha256"]
    assert report["label_integrity"]["v1_baseline_manifest_sha256"]["INT-01"]
    assert report["measurement_purpose"] == "actual_measurement_completeness"
    assert report["document_links"] == [{
        "document_id": "INT-01",
        "source_sha256": SOURCE_A,
        "v1_status": "success",
        "v2_status": "success",
        "v1_baseline_manifest_sha256": report["label_integrity"]["v1_baseline_manifest_sha256"]["INT-01"],
        "validation_decision_exclusion_reason": None,
    }]

    changed = prepared[0]
    changed["items"][0]["expected_validation_decision"] = "reject"
    label_path.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ValidationEffectError, match="SHA-256"):
        evaluate_validation_effect(
            evaluation_origin="actual",
            labels=None,
            v1_outcomes=[_outcome("INT-01", SOURCE_A, [_item("ITEM")])],
            v2_outcomes=[_outcome("INT-01", SOURCE_A, [_item("ITEM")])],
            frozen_label_manifest=frozen_manifest,
            baseline_root=baseline_root,
        )


def test_actual_measurement_cannot_bypass_frozen_manifest():
    labels = [_label("SYN-A", SOURCE_A, [_label_item("ITEM")])]
    outcome = [_outcome("SYN-A", SOURCE_A, [_item("ITEM")])]
    with pytest.raises(ValidationEffectError, match="동결 라벨"):
        evaluate_validation_effect(
            evaluation_origin="actual",
            labels=labels,
            v1_outcomes=outcome,
            v2_outcomes=outcome,
        )
