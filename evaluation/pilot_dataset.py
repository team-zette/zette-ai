"""원본 검수 기록을 보존하는 제한 파일럿 파생 정답과 범위 승인 검사."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from evaluation.execution import (
    ROOT, EvaluationDocument, EvaluationExecutionError, _private_path, _review_date,
    _strict_json, digest, file_digest,
)
from evaluation.extraction_metrics import POLICY_VERSION, _validator
from evaluation.validators.validation_helpers import lint_answer

LABEL_ROOT = ROOT / "evaluation/labels/ground_truth"
REPORT_ROOT = ROOT / "evaluation/validation_reports"
DEFAULT_READINESS = REPORT_ROOT / "pilot_readiness_2026-12-11.json"
APPROVED_PATCHES = {
    "update:S02:DOC-001", "update:S03:DOC-001", "update:Y02:DOC-001",
    "update:B02:DOC-001", "update:B03:EL-002", "update:S03:ACT-001",
}
S01_PATCHES = {"update:S01:DOC-009", "update:S01:ACT-004"}
EXCLUSIONS = {
    "B02:ACT-008": "원문과 기존 의미/인용 불일치",
    "B03:DOC-008": "적용 조건 미확정",
    "B03:DOC-014": "유효기간/적용 조건 미확정",
    "Y01:DOC-015": "인접 양식의 범위 미확정",
}
COVERAGE_CONTROLS = ["Y05-PER-003", "Y05-PER-004", "Y05-PER-005", "Y03-EL-016"]
METRIC_SCOPE = {
    "policy_version": POLICY_VERSION,
    "primary": ["reviewed_reference_recovery", "eligible_date_exact_match", "schema_validity",
                "failure_count", "timeout_count", "latency", "observed_usage_cost"],
    "withheld": ["global_precision", "global_f1", "complete_document_extraction_rate"],
    "withheld_reason": "정답의 원문 전체 완전성이 미확정이며 미라벨 추가 출력은 미판정",
    "evidence_metrics": "근거 위치 대조 미완료 범위는 N/A",
    "independent_holdout": False,
}


def _read(path: Path, root: Path) -> dict[str, Any]:
    _private_path(path, root)
    try:
        result = _strict_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise EvaluationExecutionError("파일럿 비공개 JSON을 읽을 수 없습니다.") from None
    if not isinstance(result, dict):
        raise EvaluationExecutionError("파일럿 JSON은 객체여야 합니다.")
    return result


def _validate_label(label: dict[str, Any]) -> None:
    version = label.get("schema_version")
    if (version not in {"1.0.0", "1.1.0"}
            or not _validator(version, include_document=True).is_valid(label)
            or lint_answer(label, enforce_current_contract=version == "1.1.0")):
        raise EvaluationExecutionError("파생 정답의 스키마·의미 검증이 실패했습니다.")
    ids = [i["item_id"] for items in label["fields"].values() for i in items]
    if len(ids) != len(set(ids)):
        raise EvaluationExecutionError("파생 정답에 중복 ID가 있습니다.")


def _excluded_closure(fields: dict[str, list], excluded: dict[str, str]) -> dict[str, str]:
    """제외 항목에 의존하는 행동과 같은 서류 대안 그룹 전체를 보수적으로 제외한다."""
    excluded = dict(excluded)
    all_ids = {i["item_id"] for items in fields.values() for i in items}
    if set(excluded) - all_ids:
        raise EvaluationExecutionError("품질 제외 항목의 참조가 없습니다.")
    while True:
        before = set(excluded)
        for item in fields["required_actions"]:
            value = item.get("normalized_value") or {}
            if set(value.get("dependency_item_ids", [])) & set(excluded):
                excluded.setdefault(item["item_id"], "제외 항목에 의존하는 행동의 범위 폐쇄")
        groups: dict[str, list[str]] = {}
        for item in fields["required_documents"]:
            group = (item.get("normalized_value") or {}).get("alternative_group_id")
            if group:
                groups.setdefault(group, []).append(item["item_id"])
        for ids in groups.values():
            if set(ids) & set(excluded):
                for item_id in ids:
                    excluded.setdefault(item_id, "제외 서류의 대안 그룹 범위 폐쇄")
        if before == set(excluded):
            return excluded


def _materialize(original: dict, review: dict, patches: list[dict]) -> tuple[dict, dict]:
    label = deepcopy(original)
    originals = {(f, i["item_id"]): i for f, items in original["fields"].items() for i in items}
    checked = review.get("items", [])
    keys = [(i.get("field_name"), i.get("item_id")) for i in checked]
    if len(keys) != len(set(keys)) or set(keys) != set(originals):
        raise EvaluationExecutionError("원본과 사람 검수의 항목 참조가 다릅니다.")
    patch_by_id = {p["after"]["item_id"]: p for p in patches}
    scopes: dict[str, str] = {}
    for item, key in zip(checked, keys):
        if item.get("original_item") != originals[key]:
            raise EvaluationExecutionError("검수 원본 항목이 현재 원본 정답과 다릅니다.")
        decision = item.get("decision")
        if item.get("exclude") is not False:
            raise EvaluationExecutionError("원본 검수의 제외 판정은 별도 범위 확인이 필요합니다.")
        if decision in {"approved", "corrected"} and (
                not isinstance(item.get("reviewer"), str) or not item["reviewer"].strip()
                or not _review_date(item.get("reviewed_at"))):
            raise EvaluationExecutionError("사람 판정의 검수자·검수일이 없습니다.")
        if decision == "corrected":
            effective = item.get("corrected_item")
            if not isinstance(effective, dict):
                raise EvaluationExecutionError("사람 수정 판정에 수정안이 없습니다.")
        elif decision == "approved":
            effective = item["original_item"]
        elif decision == "deferred" and item["item_id"] in patch_by_id:
            effective = item["original_item"]
        else:
            raise EvaluationExecutionError("범위 승인으로 해결되지 않은 미검수 항목입니다.")
        patch = patch_by_id.get(item["item_id"])
        if patch:
            if patch["before"] != effective:
                raise EvaluationExecutionError("필수 정정 전후값이 현재 검수 결과와 다릅니다.")
            effective = patch["after"]
        if effective.get("item_id") != item["item_id"]:
            raise EvaluationExecutionError("수정안의 항목 ID가 다릅니다.")
        scope = item.get("scope")
        if not isinstance(scope, str) or not scope.strip():
            raise EvaluationExecutionError("사람 검수의 평가 범위가 없습니다.")
        scopes[item["item_id"]] = scope
        field, item_id = key
        index = next(n for n, i in enumerate(label["fields"][field]) if i["item_id"] == item_id)
        label["fields"][field][index] = deepcopy(effective)
    for field, items in label["fields"].items():
        values = [scopes[i["item_id"]] for i in items]
        if len(values) != len(set(values)):
            raise EvaluationExecutionError("필드 안의 평가 범위가 중복됩니다.")
    _validate_label(label)
    return label, scopes


def build_pilot_dataset(
    *, output_dir: Path, approval_reference: str,
    s01_policy: str = "pending", readiness_path: Path = DEFAULT_READINESS,
    bundle_path: Path | None = None, version: str = "pilot-13-v1.0.0",
) -> Path:
    """승인된 정책만 적용한 파생 정답을 신규 경로에 기록한다. 원본은 수정하지 않는다."""
    if s01_policy not in {"pending", "apply", "exclude"}:
        raise EvaluationExecutionError("S01 정책은 pending/apply/exclude 중 하나여야 합니다.")
    if not isinstance(approval_reference, str) or not approval_reference.strip() or not version:
        raise EvaluationExecutionError("명시적 범위 승인 참조와 버전이 필요합니다.")
    _private_path(output_dir, LABEL_ROOT)
    if output_dir.exists():
        raise EvaluationExecutionError("기존 파생 데이터셋은 덮어쓸 수 없습니다.")
    readiness = _read(readiness_path, REPORT_ROOT)
    bundle_path = bundle_path or LABEL_ROOT / "human_label_review_results-2.backup.2f466540a8e2.json"
    bundle = _read(bundle_path, LABEL_ROOT)
    if file_digest(bundle_path) != readiness.get("baseline_bundle_sha256"):
        raise EvaluationExecutionError("원본 검수 백업 해시가 다릅니다.")
    patches = [p for p in readiness["batch_patch_proposals"]
               if p["proposal_id"] in APPROVED_PATCHES | (S01_PATCHES if s01_policy == "apply" else set())]
    expected = APPROVED_PATCHES | (S01_PATCHES if s01_policy == "apply" else set())
    if {p["proposal_id"] for p in patches} != expected or len(patches) != len(expected):
        raise EvaluationExecutionError("승인된 필수 정정 목록이 다릅니다.")
    docs = bundle.get("reviews", [])
    if len(docs) != 13 or len({d["document_id"] for d in docs}) != 13:
        raise EvaluationExecutionError("제한 파일럿은 기존 13문서로 고정됩니다.")
    generated = []
    for review in docs:
        document_id = review["document_id"]
        original_path = LABEL_ROOT / f"{document_id}_answer.json"
        original = _read(original_path, LABEL_ROOT)
        if file_digest(original_path) != review["label_sha256"]:
            raise EvaluationExecutionError("원본 정답의 해시가 검수 당시와 다릅니다.")
        own_patches = [p for p in patches if p["proposal_id"].split(":")[1] == document_id]
        label, scopes = _materialize(original, review, own_patches)
        source_path = ROOT / label["document"]["local_file"]
        _private_path(source_path, ROOT / "evaluation/documents/originals")
        source_hash = file_digest(source_path)
        if source_hash != review["source_sha256"] or source_hash != label["document"]["sha256"]:
            raise EvaluationExecutionError("원본 문서 해시가 검수 당시와 다릅니다.")
        excluded = {key.split(":")[1]: reason for key, reason in EXCLUSIONS.items()
                    if key.split(":")[0] == document_id}
        if document_id == "S01" and s01_policy in {"pending", "exclude"}:
            excluded.update({"DOC-009": "사용자 조건 판단 미반영", "ACT-004": "사용자 조건 판단 미반영"})
        excluded = _excluded_closure(label["fields"], excluded)
        generated.append((label, {
            "document_id": document_id, "source_file": source_path.relative_to(ROOT).as_posix(),
            "source_sha256": source_hash, "original_label_file": original_path.relative_to(ROOT).as_posix(),
            "original_label_sha256": file_digest(original_path), "original_document_status": review["status"],
            "original_review_sha256": digest(review), "scopes": scopes, "excluded_items": excluded,
            "field_counts": {f: len(items) for f, items in label["fields"].items()},
            "quality_field_counts": {f: sum(i["item_id"] not in excluded for i in items)
                                     for f, items in label["fields"].items()},
        }))
    if sum(sum(row["field_counts"].values()) for _, row in generated) != 325:
        raise EvaluationExecutionError("기존 325항목의 누락 또는 추가가 있습니다.")
    output_dir.mkdir(parents=True, exist_ok=False)
    for label, row in generated:
        path = output_dir / f"{row['document_id']}_answer.json"
        path.write_text(json.dumps(label, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        row.update(label_file=path.relative_to(ROOT).as_posix(), label_sha256=file_digest(path))
    manifest = {
        "artifact_kind": "limited_pilot_dataset", "schema_version": "1.0.0",
        "dataset_version": version, "status": "prepared" if s01_policy == "pending" else "frozen",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "scope_approval": {"approved": True, "reference": approval_reference,
                           "scope": "limited_pilot_not_full_document_confirmation", "s01_policy": s01_policy},
        "baseline_bundle_file": bundle_path.relative_to(ROOT).as_posix(),
        "baseline_bundle_sha256": file_digest(bundle_path),
        "readiness_file": readiness_path.relative_to(ROOT).as_posix(),
        "readiness_sha256": file_digest(readiness_path), "applied_patches": patches,
        "coverage_controls": COVERAGE_CONTROLS, "metric_scope": METRIC_SCOPE,
        "human_decision_counts": dict(Counter(i["decision"] for d in docs for i in d["items"])),
        "documents": [r for _, r in generated], "original_item_count": 325,
        "quality_item_count": sum(sum(r["quality_field_counts"].values()) for _, r in generated),
        "split": "development", "split_note": "기존 자산 재사용 개발 파일럿; 독립 검증 아님",
    }
    manifest_path = output_dir / "pilot_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def require_pilot_document(document: EvaluationDocument, manifest_path: Path) -> dict[str, Any]:
    """전체 문서 확정과 구분한 승인 범위·현재 해시·파생 정답을 실행 직전에 확인한다."""
    manifest = _read(manifest_path, LABEL_ROOT)
    approval = manifest.get("scope_approval", {})
    if (manifest.get("artifact_kind") != "limited_pilot_dataset" or manifest.get("status") != "frozen"
            or approval.get("approved") is not True
            or approval.get("scope") != "limited_pilot_not_full_document_confirmation"
            or not approval.get("reference") or approval.get("s01_policy") not in {"apply", "exclude"}
            or manifest.get("metric_scope") != METRIC_SCOPE
            or manifest.get("coverage_controls") != COVERAGE_CONTROLS
            or document.split != "development" or document.dataset_version != manifest.get("dataset_version")):
        raise EvaluationExecutionError("동결된 제한 파일럿 범위 승인이 필요합니다.")
    all_rows = manifest.get("documents", [])
    if (not isinstance(all_rows, list) or len(all_rows) != 13
            or len({r.get("document_id") for r in all_rows}) != 13
            or sum(sum(r["field_counts"].values()) for r in all_rows) != 325
            or manifest.get("original_item_count") != 325
            or sum(sum(r["quality_field_counts"].values()) for r in all_rows) != manifest.get("quality_item_count")):
        raise EvaluationExecutionError("파일럿 문서·항목 분모가 동결 범위와 다릅니다.")
    rows = [r for r in all_rows if r.get("document_id") == document.document_id]
    if len(rows) != 1 or document.label_path is None:
        raise EvaluationExecutionError("파일럿 문서 참조가 없거나 중복됩니다.")
    row = rows[0]
    baseline_path = ROOT / manifest["baseline_bundle_file"]
    baseline = _read(baseline_path, LABEL_ROOT)
    readiness_path = ROOT / manifest["readiness_file"]
    readiness = _read(readiness_path, REPORT_ROOT)
    if (file_digest(baseline_path) != manifest["baseline_bundle_sha256"]
            or file_digest(readiness_path) != manifest["readiness_sha256"]
            or readiness.get("baseline_bundle_sha256") != manifest["baseline_bundle_sha256"]):
        raise EvaluationExecutionError("동결 입력 해시가 다릅니다.")
    expected_ids = APPROVED_PATCHES | (S01_PATCHES if approval["s01_policy"] == "apply" else set())
    patches = [p for p in readiness["batch_patch_proposals"] if p["proposal_id"] in expected_ids]
    if (manifest.get("applied_patches") != patches or {p["proposal_id"] for p in patches} != expected_ids):
        raise EvaluationExecutionError("동결 필수 정정 목록이 다릅니다.")
    review_rows = [r for r in baseline["reviews"] if r["document_id"] == document.document_id]
    if len(review_rows) != 1:
        raise EvaluationExecutionError("원본 검수 참조가 잘못되었습니다.")
    review = review_rows[0]
    original_path = ROOT / row["original_label_file"]
    original = _read(original_path, LABEL_ROOT)
    own_patches = [p for p in patches if p["proposal_id"].split(":")[1] == document.document_id]
    expected_label, scopes = _materialize(original, review, own_patches)
    label = _read(document.label_path, LABEL_ROOT)
    _private_path(document.source_path, ROOT / "evaluation/documents/originals")
    excluded = {k.split(":")[1]: reason for k, reason in EXCLUSIONS.items()
                if k.split(":")[0] == document.document_id}
    if document.document_id == "S01" and approval["s01_policy"] == "exclude":
        excluded.update({"DOC-009": "사용자 조건 판단 미반영", "ACT-004": "사용자 조건 판단 미반영"})
    excluded = _excluded_closure(label["fields"], excluded)
    counts = {f: len(items) for f, items in label["fields"].items()}
    quality_counts = {f: sum(i["item_id"] not in excluded for i in items)
                      for f, items in label["fields"].items()}
    if (label != expected_label or scopes != row["scopes"] or excluded != row["excluded_items"]
            or row["field_counts"] != counts or row["quality_field_counts"] != quality_counts
            or document.label_path.resolve() != (ROOT / row["label_file"]).resolve()
            or document.source_path.resolve() != (ROOT / row["source_file"]).resolve()
            or label["document"]["document_id"] != document.document_id
            or label["document"]["local_file"] != row["source_file"]
            or file_digest(document.label_path) != row["label_sha256"]
            or file_digest(document.source_path) != row["source_sha256"]
            or row["source_sha256"] != document.source_sha256
            or label["document"]["sha256"] != document.source_sha256
            or file_digest(original_path) != row["original_label_sha256"]
            or row["original_label_sha256"] != review["label_sha256"]
            or digest(review) != row["original_review_sha256"]
            or row["original_document_status"] != review["status"]):
        raise EvaluationExecutionError("파일럿 정답·원본·검수·평가 범위가 동결 당시와 다릅니다.")
    return {"source_sha256": row["source_sha256"], "label_sha256": row["label_sha256"],
            "review_sha256": digest(review), "pilot_manifest_sha256": file_digest(manifest_path),
            "scope_approval_reference": approval["reference"],
            "full_document_confirmation": review["status"] == "confirmed",
            "quality_item_count": sum(row["quality_field_counts"].values())}
