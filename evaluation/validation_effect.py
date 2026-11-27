"""V1/V2 검증 효과를 측정하는 독립 평가 모듈.

이 모듈은 모델 또는 추출 성능을 평가하지 않는다. 원문 기준 기대 라벨과 정규화한
V1/V2 결과를 비교하여 검증 판정의 정확성(M1, M2, M5, M6)과 검증 뒤 서비스
결과의 손실(M3, M4)을 구분한다. 실제 평가에서는 V2를 실행하기 *전에*
``prepare_actual_validation_effect_inputs``로 동결 라벨과 V1 기준선 해시를
검사해야 하며, 계산 시에도 같은 검사를 반복한다.

입력 결과는 다음의 최소 형태를 사용한다. 운영 성공/실패 봉투를 이 형태로 바꾸는
어댑터의 책임은 실행 경로에 있다.

.. code-block:: json

  {
    "document_id": "...", "source_sha256": "...", "status": "success",
    "items": [{
      "field_name": "periods", "item_id": "PER-001",
      "validation_decision": "accept", "review_required": false,
      "date_conflict": false, "value_state": "present"
    }]
  }

``status=failure`` 결과에는 부분 항목을 넣을 수 없다. 이 제약은 문서 거부(M4)와
성공 결과 내 항목 손실(M3)을 혼동하지 않게 한다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from evaluation.validation_baseline import (
    ValidationArtifactError,
    sha256_file,
    validate_frozen_validation_label_manifest,
    validate_validation_label,
)


EVALUATION_ORIGINS = {"synthetic", "actual"}
DOCUMENT_STATUSES = {"success", "failure"}
VALIDATION_DECISIONS = {"accept", "review", "reject"}
VALUE_STATES = {"present", "not_found", "insufficient_evidence", "unverified"}
LOSS_VALUE_STATES = {"not_found", "insufficient_evidence", "unverified"}
VERIFIED_ORIGINAL = "verified_original"


class ValidationEffectError(ValueError):
    """검증 효과 측정 입력 또는 연결 관계의 계약 위반."""


def prepare_actual_validation_effect_inputs(
    frozen_label_manifest: Path,
    baseline_root: Path,
) -> list[dict[str, Any]]:
    """V2 실행 전에 동결 라벨과 V1 기준선의 해시를 확인해 라벨을 읽는다.

    이 함수는 실제 문서 평가 전용이다. 해시 또는 연결된 기준선이 달라지면 예외를
    내므로, 그 상태에서 V2 실행이나 V1/V2 비교를 계속할 수 없다.
    """
    try:
        validate_frozen_validation_label_manifest(frozen_label_manifest, baseline_root)
    except ValidationArtifactError as exc:
        raise ValidationEffectError(str(exc)) from exc

    manifest = _read_json_object(frozen_label_manifest, "frozen_label_manifest")
    labels: list[dict[str, Any]] = []
    root = frozen_label_manifest.parent.resolve()
    for descriptor in manifest["labels"]:
        path = _safe_relative_json_path(root, descriptor.get("path"), "labels[].path")
        label = _read_json_object(path, "validation_label")
        _validate_label_origin(label, "actual")
        labels.append(label)
    return labels


def evaluate_validation_effect(
    *,
    evaluation_origin: str,
    labels: Sequence[Mapping[str, Any]] | None,
    v1_outcomes: Sequence[Mapping[str, Any]],
    v2_outcomes: Sequence[Mapping[str, Any]],
    frozen_label_manifest: Path | None = None,
    baseline_root: Path | None = None,
) -> dict[str, Any]:
    """M1–M6를 계산해 합성 또는 실제 평가 보고서를 반환한다.

    ``evaluation_origin``은 반드시 ``synthetic`` 또는 ``actual`` 하나다. 두 출처의
    라벨이나 결과를 한 보고서에서 섞을 수 없다. 실제 평가는 동결 매니페스트와 V1
    기준선 루트를 필수로 받아 해시를 검증한다. 합성 평가는 공개 합성 라벨만 받는다.

    수치 임계값이나 합격/불합격 판정은 의도적으로 만들지 않는다. 합성 보고서는
    계약·기대 동작 검사에, 실제 보고서는 측정 완결성 확인에 사용한다.
    """
    if evaluation_origin not in EVALUATION_ORIGINS:
        raise ValidationEffectError("evaluation_origin은 synthetic 또는 actual이어야 합니다.")

    if evaluation_origin == "actual":
        if frozen_label_manifest is None or baseline_root is None:
            raise ValidationEffectError(
                "실제 평가는 동결 라벨 매니페스트와 V1 기준선 루트가 필요합니다."
            )
        frozen_labels = prepare_actual_validation_effect_inputs(
            frozen_label_manifest,
            baseline_root,
        )
        if labels is not None and not _same_labels(labels, frozen_labels):
            raise ValidationEffectError("실제 평가는 동결 매니페스트의 라벨만 사용해야 합니다.")
        prepared_labels = frozen_labels
        frozen_manifest = _read_json_object(frozen_label_manifest, "frozen_label_manifest")
        descriptors = {
            entry["document_id"]: entry
            for entry in frozen_manifest["labels"]
            if isinstance(entry, dict) and isinstance(entry.get("document_id"), str)
        }
        label_integrity = {
            "status": "frozen_manifest_verified",
            "frozen_label_manifest_sha256": sha256_file(frozen_label_manifest),
            "label_schema_versions": sorted({label["schema_version"] for label in prepared_labels}),
            "v1_baseline_manifest_sha256": {
                document_id: descriptor.get("baseline_manifest_sha256")
                for document_id, descriptor in sorted(descriptors.items())
            },
        }
    else:
        if frozen_label_manifest is not None or baseline_root is not None:
            raise ValidationEffectError("합성 평가는 실제 동결 라벨 또는 기준선을 참조할 수 없습니다.")
        if labels is None:
            raise ValidationEffectError("합성 평가는 합성 검증 라벨이 필요합니다.")
        prepared_labels = [dict(label) for label in labels]
        descriptors = {}
        label_integrity = {
            "status": "synthetic_label_validated",
            "frozen_label_manifest_sha256": None,
            "label_schema_versions": sorted({label["schema_version"] for label in prepared_labels}),
        }

    label_items, documents = _index_labels(prepared_labels, evaluation_origin)
    v1 = _index_outcomes(v1_outcomes, documents, "V1")
    v2 = _index_outcomes(v2_outcomes, documents, "V2")
    _validate_outcome_coverage(label_items, v1, "V1")
    v2_contract_violations = _validate_outcome_coverage(
        label_items,
        v2,
        "V2",
        report_missing=True,
    )

    eligible = [item for item in label_items if item["label"]["source_truth_status"] == VERIFIED_ORIGINAL]
    excluded = len(label_items) - len(eligible)
    m1 = _unsupported_detection(eligible, v2)
    m2 = _normal_item_false_positive(eligible, v2)
    m3 = _successful_result_value_loss(eligible, v1, v2)
    m4 = _document_rejection_value_loss(eligible, v1, v2)
    m5 = _binary_decision_metric(
        metric_id="M5",
        name="date_conflict_decision",
        items=eligible,
        outcomes=v2,
        expected_key="expected_date_conflict",
        observed_key="date_conflict",
    )
    m6 = _binary_decision_metric(
        metric_id="M6",
        name="review_required_decision",
        items=eligible,
        outcomes=v2,
        expected_key="expected_review_required",
        observed_key="review_required",
    )

    return {
        "schema_version": "1.0.0",
        "evaluation_origin": evaluation_origin,
        "measurement_purpose": (
            "synthetic_behavior_and_contract_verification"
            if evaluation_origin == "synthetic"
            else "actual_measurement_completeness"
        ),
        "label_integrity": label_integrity,
        "performance_threshold": None,
        "coverage": {
            "label_documents": len(documents),
            "label_items": len(label_items),
            "eligible_verified_original_items": len(eligible),
            "excluded_non_verified_original_items": excluded,
            "v1_documents": len(v1),
            "v2_documents": len(v2),
        },
        "document_links": _document_links(documents, v1, v2, descriptors),
        "outcome_contract_integrity": {
            "status": "violated" if v2_contract_violations else "valid",
            "violations": v2_contract_violations,
        },
        "metrics": {"M1": m1, "M2": m2, "M3": m3, "M4": m4, "M5": m5, "M6": m6},
    }


def _document_links(
    documents: Mapping[str, str],
    v1: Mapping[str, dict[str, Any]],
    v2: Mapping[str, dict[str, Any]],
    descriptors: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """실제 측정의 라벨·V1·V2 연결과 문서 단위 제외 사유를 남긴다."""
    links = []
    for document_id, source_sha256 in sorted(documents.items()):
        v1_status = v1[document_id]["status"]
        v2_status = v2[document_id]["status"]
        links.append(
            {
                "document_id": document_id,
                "source_sha256": source_sha256,
                "v1_status": v1_status,
                "v2_status": v2_status,
                "v1_baseline_manifest_sha256": descriptors.get(document_id, {}).get(
                    "baseline_manifest_sha256"
                ),
                "validation_decision_exclusion_reason": (
                    "v1_document_failure" if v1_status == "failure"
                    else "v2_document_failure" if v2_status == "failure"
                    else None
                ),
            }
        )
    return links


def _unsupported_detection(
    items: Sequence[dict[str, Any]],
    v2: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    """M1: 기대된 판정으로 비지원 값을 탐지한 후보의 비율."""
    labeled = [item for item in items if item["label"]["supported_value"] is False]
    candidates = [item for item in labeled if _has_v2_item(v2, item)]
    correct = sum(
        _v2_item(v2, item)["validation_decision"]
        == item["label"]["expected_validation_decision"]
        for item in candidates
    )
    return _rate_metric(
        metric_id="M1",
        name="unsupported_value_detection",
        numerator=correct,
        denominator=len(candidates),
        unit="candidate_item",
        definition=(
            "expected validation decision matched for a labeled unsupported candidate in a "
            "V2-success document; document failures are reported separately from validation "
            "decisions"
        ),
        excluded_v2_failed_document_candidates=_failed_document_item_count(labeled, v2),
        excluded_missing_success_items=_missing_success_item_count(labeled, v2),
    )


def _normal_item_false_positive(
    items: Sequence[dict[str, Any]],
    v2: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    """M2: 오류·검토·거부가 기대되지 않은 정상 후보의 판정 오검출."""
    labeled = [
        item
        for item in items
        if item["label"]["expected_validation_decision"] == "accept"
        and item["label"]["supported_value"] is True
        and item["label"]["expected_review_required"] is False
        and item["label"]["expected_date_conflict"] is False
    ]
    candidates = [item for item in labeled if _has_v2_item(v2, item)]
    mismatches = sum(
        _v2_item(v2, item)["validation_decision"]
        != item["label"]["expected_validation_decision"]
        for item in candidates
    )
    return _rate_metric(
        metric_id="M2",
        name="normal_item_false_positive",
        numerator=mismatches,
        denominator=len(candidates),
        unit="candidate_item",
        definition=(
            "validation decisions differing from the expected accept decision, only where "
            "error, review, and rejection are not expected; V2 document failures are excluded"
        ),
        excluded_v2_failed_document_candidates=_failed_document_item_count(labeled, v2),
        excluded_missing_success_items=_missing_success_item_count(labeled, v2),
    )


def _successful_result_value_loss(
    items: Sequence[dict[str, Any]],
    v1: Mapping[str, dict[str, Any]],
    v2: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    """M3: 두 실행이 성공한 문서에서 V1 지원 값이 사라진 항목의 비율."""
    candidates = [
        item
        for item in items
        if _is_v1_supported_value(v1, item)
        and v2[item["document_id"]]["status"] == "success"
    ]
    missing = sum(_find_item(v2, item) is None for item in candidates)
    state_losses = {
        state: sum(
            (observed := _find_item(v2, item)) is not None
            and observed["value_state"] == state
            for item in candidates
        )
        for state in sorted(LOSS_VALUE_STATES)
    }
    metric = _rate_metric(
        metric_id="M3",
        name="successful_result_value_loss",
        numerator=missing + sum(state_losses.values()),
        denominator=len(candidates),
        unit="item",
        definition=(
            "V1 supported values lost, not_found, insufficient_evidence, or unverified in "
            "documents where both V1 and V2 succeeded; a retained value with review is not loss"
        ),
    )
    metric["loss_breakdown"] = {"missing_item": missing, **state_losses}
    metric["missing_item_contract_violations"] = missing
    return metric


def _document_rejection_value_loss(
    items: Sequence[dict[str, Any]],
    v1: Mapping[str, dict[str, Any]],
    v2: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    """M4: V2 문서 실패 때문에 반환되지 않은 V1 지원 값의 비율."""
    candidates = [item for item in items if _is_v1_supported_value(v1, item)]
    lost = sum(v2[item["document_id"]]["status"] == "failure" for item in candidates)
    return _rate_metric(
        metric_id="M4",
        name="document_rejection_value_loss",
        numerator=lost,
        denominator=len(candidates),
        unit="item",
        definition=(
            "V1 supported values absent because the complete V2 document failed; denominator "
            "is all V1 supported values, including V2 failed documents"
        ),
    )


def _binary_decision_metric(
    *,
    metric_id: str,
    name: str,
    items: Sequence[dict[str, Any]],
    outcomes: Mapping[str, dict[str, Any]],
    expected_key: str,
    observed_key: str,
) -> dict[str, Any]:
    """M5/M6: boolean 판정의 TP/FP/FN 및 독립 정밀도·재현율을 만든다."""
    true_positive = false_positive = false_negative = 0
    labeled = list(items)
    candidates = [item for item in labeled if _has_v2_item(outcomes, item)]
    for item in candidates:
        expected = item["label"][expected_key]
        observed = _v2_item(outcomes, item)[observed_key]
        if expected and observed:
            true_positive += 1
        elif not expected and observed:
            false_positive += 1
        elif expected and not observed:
            false_negative += 1
    precision = _ratio(true_positive, true_positive + false_positive)
    recall = _ratio(true_positive, true_positive + false_negative)
    return {
        "id": metric_id,
        "name": name,
        "unit": "candidate_item",
        "definition": "precision=TP/(TP+FP); recall=TP/(TP+FN)",
        "threshold": None,
        "excluded_v2_failed_document_candidates": _failed_document_item_count(
            labeled, outcomes
        ),
        "excluded_missing_success_items": _missing_success_item_count(labeled, outcomes),
        "confusion_matrix": {
            "true_positive": true_positive,
            "false_positive": false_positive,
            "false_negative": false_negative,
        },
        "precision": precision,
        "recall": recall,
    }


def _rate_metric(
    *,
    metric_id: str,
    name: str,
    numerator: int,
    denominator: int,
    unit: str,
    definition: str,
    excluded_v2_failed_document_candidates: int = 0,
    excluded_missing_success_items: int = 0,
) -> dict[str, Any]:
    return {
        "id": metric_id,
        "name": name,
        "unit": unit,
        "definition": definition,
        "threshold": None,
        "excluded_v2_failed_document_candidates": excluded_v2_failed_document_candidates,
        "excluded_missing_success_items": excluded_missing_success_items,
        "numerator": numerator,
        "denominator": denominator,
        "rate": _ratio(numerator, denominator),
    }


def _ratio(numerator: int, denominator: int) -> dict[str, Any]:
    """분모가 0이면 수치를 만들지 않고 not_applicable을 명시한다."""
    if denominator == 0:
        return {"status": "not_applicable", "value": None, "denominator": denominator}
    return {
        "status": "measured",
        "value": numerator / denominator,
        "denominator": denominator,
    }


def _index_labels(
    labels: Sequence[Mapping[str, Any]],
    evaluation_origin: str,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if not labels:
        raise ValidationEffectError("검증 효과 측정에는 하나 이상의 라벨이 필요합니다.")
    documents: dict[str, str] = {}
    indexed: list[dict[str, Any]] = []
    seen_items: set[tuple[str, str, str]] = set()
    for raw_label in labels:
        label = dict(raw_label)
        _validate_label_origin(label, evaluation_origin)
        document = label["document"]
        document_id = document["document_id"]
        if document_id in documents:
            raise ValidationEffectError("문서별 검증 라벨은 하나여야 합니다.")
        documents[document_id] = document["source_sha256"]
        for item in label["items"]:
            key = (document_id, item["field_name"], item["item_id"])
            if key in seen_items:
                raise ValidationEffectError("검증 라벨 항목 식별자가 중복됩니다.")
            seen_items.add(key)
            indexed.append({
                "document_id": document_id,
                "field_name": item["field_name"],
                "item_id": item["item_id"],
                "label": item,
            })
    return indexed, documents


def _validate_label_origin(label: Mapping[str, Any], evaluation_origin: str) -> None:
    try:
        validate_validation_label(label)
    except ValidationArtifactError as exc:
        raise ValidationEffectError(str(exc)) from exc
    classification = label["document"]["source_classification"]
    required = "synthetic" if evaluation_origin == "synthetic" else "internal_evaluation"
    if classification != required:
        raise ValidationEffectError(
            f"{evaluation_origin} 평가는 source_classification={required!r} 라벨만 사용할 수 있습니다."
        )


def _index_outcomes(
    outcomes: Sequence[Mapping[str, Any]],
    documents: Mapping[str, str],
    version: str,
) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for raw_outcome in outcomes:
        outcome = _validate_outcome(raw_outcome, version)
        document_id = outcome["document_id"]
        if document_id in indexed:
            raise ValidationEffectError(f"{version} 결과의 document_id가 중복됩니다.")
        if document_id not in documents:
            raise ValidationEffectError(f"{version} 결과가 라벨 없는 문서를 포함합니다.")
        if outcome["source_sha256"] != documents[document_id]:
            raise ValidationEffectError(f"{version} 결과와 검증 라벨의 원문 SHA-256이 다릅니다.")
        indexed[document_id] = outcome
    if set(indexed) != set(documents):
        raise ValidationEffectError(f"{version} 결과가 모든 라벨 문서와 연결되어야 합니다.")
    return indexed


def _validate_outcome(raw_outcome: Mapping[str, Any], version: str) -> dict[str, Any]:
    if not isinstance(raw_outcome, Mapping):
        raise ValidationEffectError(f"{version} 결과는 객체여야 합니다.")
    required = {"document_id", "source_sha256", "status", "items"}
    if set(raw_outcome) != required:
        raise ValidationEffectError(f"{version} 결과는 {sorted(required)}만 포함해야 합니다.")
    document_id = raw_outcome.get("document_id")
    source_sha256 = raw_outcome.get("source_sha256")
    if not isinstance(document_id, str) or not document_id:
        raise ValidationEffectError(f"{version}.document_id가 필요합니다.")
    if not _is_sha256(source_sha256):
        raise ValidationEffectError(f"{version}.source_sha256은 소문자 SHA-256이어야 합니다.")
    status = raw_outcome.get("status")
    if status not in DOCUMENT_STATUSES:
        raise ValidationEffectError(f"{version}.status는 success 또는 failure여야 합니다.")
    items = raw_outcome.get("items")
    if not isinstance(items, list):
        raise ValidationEffectError(f"{version}.items는 배열이어야 합니다.")
    if status == "failure" and items:
        raise ValidationEffectError(f"{version} 실패 결과에는 부분 항목을 넣을 수 없습니다.")

    normalized = dict(raw_outcome)
    normalized_items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw_item in items:
        if not isinstance(raw_item, Mapping):
            raise ValidationEffectError(f"{version}.items[]는 객체여야 합니다.")
        required_item = {
            "field_name", "item_id", "validation_decision", "review_required",
            "date_conflict", "value_state",
        }
        if set(raw_item) != required_item:
            raise ValidationEffectError(f"{version}.items[]는 {sorted(required_item)}만 포함해야 합니다.")
        item = dict(raw_item)
        key = (item.get("field_name"), item.get("item_id"))
        if not all(isinstance(value, str) and value for value in key):
            raise ValidationEffectError(f"{version}.items[]의 field_name과 item_id가 필요합니다.")
        if key in seen:
            raise ValidationEffectError(f"{version}.items[]의 field_name/item_id가 중복됩니다.")
        seen.add(key)
        if item["validation_decision"] not in VALIDATION_DECISIONS:
            raise ValidationEffectError(f"{version}.items[].validation_decision이 잘못되었습니다.")
        if item["value_state"] not in VALUE_STATES:
            raise ValidationEffectError(f"{version}.items[].value_state가 잘못되었습니다.")
        if not isinstance(item["review_required"], bool) or not isinstance(item["date_conflict"], bool):
            raise ValidationEffectError(f"{version}.items[]의 boolean 판정이 잘못되었습니다.")
        if item["validation_decision"] == "accept" and item["review_required"]:
            raise ValidationEffectError(f"{version}.items[] accept 판정은 review_required가 될 수 없습니다.")
        normalized_items.append(item)
    normalized["items"] = normalized_items
    return normalized


def _validate_outcome_coverage(
    label_items: Sequence[dict[str, Any]],
    outcomes: Mapping[str, dict[str, Any]],
    version: str,
    *,
    report_missing: bool = False,
) -> list[dict[str, str]]:
    expected_by_document: dict[str, set[tuple[str, str]]] = {}
    for item in label_items:
        expected_by_document.setdefault(item["document_id"], set()).add(
            (item["field_name"], item["item_id"])
        )
    violations: list[dict[str, str]] = []
    for document_id, expected in expected_by_document.items():
        outcome = outcomes[document_id]
        if outcome["status"] == "failure":
            continue
        actual = {(item["field_name"], item["item_id"]) for item in outcome["items"]}
        unexpected = actual - expected
        missing = expected - actual
        if unexpected or (missing and not report_missing):
            raise ValidationEffectError(
                f"{version} 성공 결과는 라벨 항목을 정확히 한 번씩 포함해야 합니다."
            )
        for field_name, item_id in sorted(missing):
            violations.append({
                "version": version,
                "document_id": document_id,
                "field_name": field_name,
                "item_id": item_id,
                "code": "MISSING_REQUIRED_ITEM",
            })
    return violations


def _is_v1_supported_value(v1: Mapping[str, dict[str, Any]], item: Mapping[str, Any]) -> bool:
    if item["label"]["supported_value"] is not True:
        return False
    document = v1[item["document_id"]]
    return document["status"] == "success" and _v2_item(v1, item)["value_state"] == "present"


def _has_v2_item(outcomes: Mapping[str, dict[str, Any]], item: Mapping[str, Any]) -> bool:
    return (
        outcomes[item["document_id"]]["status"] == "success"
        and _find_item(outcomes, item) is not None
    )


def _missing_success_item_count(
    items: Sequence[dict[str, Any]],
    outcomes: Mapping[str, dict[str, Any]],
) -> int:
    return sum(
        outcomes[item["document_id"]]["status"] == "success"
        and _find_item(outcomes, item) is None
        for item in items
    )


def _failed_document_item_count(
    items: Sequence[dict[str, Any]],
    outcomes: Mapping[str, dict[str, Any]],
) -> int:
    return sum(outcomes[item["document_id"]]["status"] == "failure" for item in items)


def _find_item(
    outcomes: Mapping[str, dict[str, Any]],
    item: Mapping[str, Any],
) -> dict[str, Any] | None:
    outcome = outcomes[item["document_id"]]
    if outcome["status"] != "success":
        return None
    expected = (item["field_name"], item["item_id"])
    return next(
        (
            candidate
            for candidate in outcome["items"]
            if (candidate["field_name"], candidate["item_id"]) == expected
        ),
        None,
    )


def _v2_item(outcomes: Mapping[str, dict[str, Any]], item: Mapping[str, Any]) -> dict[str, Any]:
    outcome = outcomes[item["document_id"]]
    if outcome["status"] != "success":
        raise ValidationEffectError("성공 문서 항목이 필요한 지표에 실패 결과를 사용할 수 없습니다.")
    candidate = _find_item(outcomes, item)
    if candidate is not None:
        return candidate
    raise ValidationEffectError("라벨 항목에 연결된 결과가 없습니다.")


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationEffectError(f"{label}을 읽을 수 없습니다.") from exc
    if not isinstance(data, dict):
        raise ValidationEffectError(f"{label}은 객체여야 합니다.")
    return data


def _safe_relative_json_path(root: Path, raw_path: Any, label: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path:
        raise ValidationEffectError(f"{label}은 비어 있지 않은 상대 JSON 경로여야 합니다.")
    relative = Path(raw_path)
    if relative.is_absolute() or relative.suffix != ".json" or ".." in relative.parts:
        raise ValidationEffectError(f"{label}은 상대 JSON 경로여야 합니다.")
    path = (root / relative).resolve()
    if root not in path.parents or not path.is_file():
        raise ValidationEffectError(f"{label}이 동결 라벨 디렉터리 밖을 가리킵니다.")
    return path


def _same_labels(
    supplied: Iterable[Mapping[str, Any]],
    frozen: Iterable[Mapping[str, Any]],
) -> bool:
    return _canonical_json(list(supplied)) == _canonical_json(list(frozen))


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )
