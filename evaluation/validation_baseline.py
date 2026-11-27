"""V1 기준선과 원문 검증 라벨의 비공개 보존·동결 규칙.

이 모듈은 실제 사용자 업로드 문서를 평가 자산으로 취급하지 않는다. 실제 기준선은
백엔드가 보존하는 내부 평가 원본의 SHA-256만 참조하고, 원본 파일을 복사하거나
로그에 원문·모델 응답을 노출하지 않는다. 저장되는 모델 응답과 추적 자료는 Git에서
제외한 ``evaluation/validation_baselines`` 아래에만 둔다.
"""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1]
EVALUATION_DIR = ROOT / "evaluation"
BASELINE_RELATIVE_ROOT = Path("validation_baselines")
LABEL_RELATIVE_ROOT = Path("labels") / "validation"
BASELINE_SCHEMA_VERSION = "1.0.0"
LABEL_SCHEMA_PATH = EVALUATION_DIR / "schemas" / "validation_label.schema.json"

ARTIFACT_NAMES = (
    "raw_model_response",
    "pre_validation_merged_result",
    "source_restoration_trace",
    "date_candidates",
    "merge_trace",
)
SOURCE_CLASSIFICATIONS = {"internal_evaluation", "synthetic"}
EXPECTED_DECISIONS = {"accept", "review", "reject"}


class ValidationArtifactError(ValueError):
    """기준선 또는 검증 라벨의 계약 위반."""


def canonical_json_bytes(value: Any) -> bytes:
    """해시와 저장에 사용하는 결정적 JSON 바이트열을 반환한다."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sha256_bytes(value: bytes) -> str:
    """바이트열의 SHA-256을 반환한다."""
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    """파일의 SHA-256을 반환한다."""
    return sha256_bytes(path.read_bytes())


def _require_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationArtifactError(f"{label}: 객체여야 합니다.")
    return value


def _require_nonempty_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationArtifactError(f"{label}: 비어 있지 않은 문자열이어야 합니다.")
    return value


def _require_sha256(value: Any, label: str) -> str:
    value = _require_nonempty_string(value, label)
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValidationArtifactError(f"{label}: 소문자 SHA-256이어야 합니다.")
    return value


def _assert_private_root(root: Path, expected_relative: Path) -> Path:
    """기준선·라벨을 프로젝트의 합의된 비공개 역할 경계로 제한한다."""
    expected_path = EVALUATION_DIR / expected_relative
    if root.absolute() != expected_path.absolute():
        raise ValidationArtifactError(
            f"비공개 자산은 evaluation/{expected_relative.as_posix()} 역할 디렉터리에만 "
            "저장할 수 있습니다."
        )
    if root.is_symlink() or any(
        parent.is_symlink()
        for parent in root.parents
        if parent == EVALUATION_DIR or EVALUATION_DIR in parent.parents
    ):
        raise ValidationArtifactError("비공개 자산 루트는 심볼릭 링크일 수 없습니다.")
    resolved = root.resolve()
    expected = expected_path.resolve()
    if resolved != expected:
        raise ValidationArtifactError(
            f"비공개 자산은 evaluation/{expected_relative.as_posix()} 역할 디렉터리에만 "
            "저장할 수 있습니다."
        )
    return resolved


def _assert_safe_file(path: Path, root: Path, label: str) -> Path:
    """역할 루트 밖 참조와 루트 내부 심볼릭 링크를 모두 거부한다."""
    unresolved = path
    resolved_root = root.resolve()
    try:
        relative = unresolved.relative_to(root)
    except ValueError as exc:
        raise ValidationArtifactError(f"{label}: 비공개 역할 디렉터리 밖 경로입니다.") from exc
    cursor = root
    for part in relative.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValidationArtifactError(f"{label}: 심볼릭 링크를 사용할 수 없습니다.")
    resolved = unresolved.resolve()
    if resolved_root not in resolved.parents or not resolved.is_file():
        raise ValidationArtifactError(f"{label}: 보존 파일이 없습니다.")
    return resolved


def _relative_json_path(value: Any, label: str) -> Path:
    raw = _require_nonempty_string(value, label)
    path = Path(raw)
    if path.is_absolute() or ".." in path.parts or path.suffix != ".json":
        raise ValidationArtifactError(f"{label}: 기준선 내부의 상대 JSON 경로여야 합니다.")
    return path


def build_v1_baseline_manifest(
    *,
    document_id: str,
    source_sha256: str,
    capture: Mapping[str, Any],
    artifact_descriptors: Mapping[str, Mapping[str, str]],
    source_classification: str = "internal_evaluation",
) -> dict[str, Any]:
    """재생 가능한 V1 기준선 매니페스트를 만든다.

    ``capture``는 model_id, execution_settings, prompt, preprocessing_version,
    rule_version, analysis_version, contract_schema_version,
    result_schema_version을 반드시 보존한다. 원시 모델 응답과 결합 전후 추적은
    ``artifact_descriptors``가 가리키는 개별 파일로 보관한다.
    """
    manifest = {
        "schema_version": BASELINE_SCHEMA_VERSION,
        "artifact_kind": "v1_validation_baseline",
        "document": {
            "document_id": document_id,
            "source_sha256": source_sha256,
            "source_owner": "backend" if source_classification == "internal_evaluation" else "evaluation",
            "source_classification": source_classification,
            "user_upload": False,
        },
        "capture": dict(capture),
        "artifacts": {name: dict(value) for name, value in artifact_descriptors.items()},
    }
    validate_v1_baseline_manifest(manifest)
    return manifest


def validate_v1_baseline_manifest(
    manifest: Mapping[str, Any],
    artifact_directory: Path | None = None,
) -> None:
    """V1 기준선의 재생 필수 정보와, 선택적으로 파일 해시를 검사한다."""
    manifest = _require_mapping(manifest, "baseline_manifest")
    if manifest.get("schema_version") != BASELINE_SCHEMA_VERSION:
        raise ValidationArtifactError("baseline_manifest.schema_version이 지원되지 않습니다.")
    if manifest.get("artifact_kind") != "v1_validation_baseline":
        raise ValidationArtifactError("baseline_manifest.artifact_kind이 잘못되었습니다.")

    document = _require_mapping(manifest.get("document"), "document")
    _require_nonempty_string(document.get("document_id"), "document.document_id")
    _require_sha256(document.get("source_sha256"), "document.source_sha256")
    classification = document.get("source_classification")
    if classification == "user_upload" or document.get("user_upload") is not False:
        raise ValidationArtifactError("실제 사용자 업로드 문서는 평가 기준선으로 사용할 수 없습니다.")
    if classification not in SOURCE_CLASSIFICATIONS:
        raise ValidationArtifactError("document.source_classification이 지원되지 않습니다.")
    expected_owner = "backend" if classification == "internal_evaluation" else "evaluation"
    if document.get("source_owner") != expected_owner:
        raise ValidationArtifactError("document.source_owner가 원본 보존 책임과 일치하지 않습니다.")

    capture = _require_mapping(manifest.get("capture"), "capture")
    for key in (
        "model_id",
        "preprocessing_version",
        "rule_version",
        "analysis_version",
        "contract_schema_version",
        "result_schema_version",
    ):
        _require_nonempty_string(capture.get(key), f"capture.{key}")
    _require_mapping(capture.get("execution_settings"), "capture.execution_settings")
    prompt = _require_mapping(capture.get("prompt"), "capture.prompt")
    _require_nonempty_string(prompt.get("version"), "capture.prompt.version")
    _require_nonempty_string(prompt.get("text"), "capture.prompt.text")

    artifacts = _require_mapping(manifest.get("artifacts"), "artifacts")
    if set(artifacts) != set(ARTIFACT_NAMES):
        raise ValidationArtifactError("artifacts는 재생 필수 추적 파일을 정확히 포함해야 합니다.")
    for name in ARTIFACT_NAMES:
        descriptor = _require_mapping(artifacts[name], f"artifacts.{name}")
        relative_path = _relative_json_path(descriptor.get("path"), f"artifacts.{name}.path")
        expected_digest = _require_sha256(descriptor.get("sha256"), f"artifacts.{name}.sha256")
        if artifact_directory is not None:
            root = artifact_directory.resolve()
            candidate = _assert_safe_file(
                root / relative_path,
                root,
                f"artifacts.{name}",
            )
            if sha256_file(candidate) != expected_digest:
                raise ValidationArtifactError(f"artifacts.{name}: SHA-256이 일치하지 않습니다.")


def write_v1_baseline_bundle(
    baseline_root: Path,
    *,
    document_id: str,
    source_sha256: str,
    capture: Mapping[str, Any],
    artifacts: Mapping[str, Any],
    source_classification: str = "internal_evaluation",
) -> Path:
    """비공개 V1 재생 묶음을 원본 복사 없이 기록하고 검증한다."""
    root = _assert_private_root(baseline_root, BASELINE_RELATIVE_ROOT)
    if set(artifacts) != set(ARTIFACT_NAMES):
        raise ValidationArtifactError("artifacts는 재생 필수 자료를 정확히 포함해야 합니다.")
    safe_document_id = _require_nonempty_string(document_id, "document_id")
    if (
        safe_document_id in {".", ".."}
        or "/" in safe_document_id
        or "\\" in safe_document_id
        or Path(safe_document_id).is_absolute()
    ):
        raise ValidationArtifactError("document_id에 경로 구분자를 사용할 수 없습니다.")

    bundle_dir = root / safe_document_id
    if bundle_dir.exists():
        raise ValidationArtifactError("기존 V1 기준선은 덮어쓸 수 없습니다.")
    bundle_dir.mkdir(parents=True, exist_ok=False)
    try:
        descriptors: dict[str, dict[str, str]] = {}
        for name in ARTIFACT_NAMES:
            artifact_path = bundle_dir / f"{name}.json"
            payload = canonical_json_bytes(artifacts[name])
            artifact_path.write_bytes(payload)
            descriptors[name] = {
                "path": artifact_path.name,
                "sha256": sha256_bytes(payload),
            }
        manifest = build_v1_baseline_manifest(
            document_id=safe_document_id,
            source_sha256=source_sha256,
            capture=capture,
            artifact_descriptors=descriptors,
            source_classification=source_classification,
        )
        manifest_path = bundle_dir / "manifest.json"
        manifest_path.write_bytes(canonical_json_bytes(manifest))
        validate_v1_baseline_manifest(manifest, bundle_dir)
        return manifest_path
    except Exception:
        for path in sorted(bundle_dir.glob("*"), reverse=True):
            path.unlink(missing_ok=True)
        bundle_dir.rmdir()
        raise


def load_v1_baseline_bundle(manifest_path: Path) -> dict[str, Any]:
    """V1 기준선 파일과 재생 필수 추적 자료의 무결성을 확인해 읽는다."""
    root = manifest_path.parent.resolve()
    safe_manifest = _assert_safe_file(root / manifest_path.name, root, "baseline_manifest")
    data = json.loads(safe_manifest.read_text(encoding="utf-8"))
    validate_v1_baseline_manifest(data, root)
    return data


def _label_validator() -> Draft202012Validator:
    schema = json.loads(LABEL_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def validate_validation_label(label: Mapping[str, Any]) -> None:
    """원문 기준 기대 검증 라벨의 구조·의미 규칙을 검사한다."""
    errors = list(_label_validator().iter_errors(label))
    if errors:
        raise ValidationArtifactError(f"validation_label: {errors[0].message}")
    document = _require_mapping(label.get("document"), "validation_label.document")
    if document.get("source_classification") not in SOURCE_CLASSIFICATIONS:
        raise ValidationArtifactError("validation_label.document.source_classification이 잘못되었습니다.")
    if document.get("user_upload") is not False:
        raise ValidationArtifactError("실제 사용자 업로드 문서는 평가 라벨로 사용할 수 없습니다.")

    seen: set[tuple[str, str]] = set()
    for item in label["items"]:
        key = (item["field_name"], item["item_id"])
        if key in seen:
            raise ValidationArtifactError("validation_label.items: field_name/item_id가 중복됩니다.")
        seen.add(key)
        if item["expected_validation_decision"] not in EXPECTED_DECISIONS:
            raise ValidationArtifactError("validation_label.items: 지원하지 않는 기대 판정입니다.")
        if item["expected_validation_decision"] == "accept" and item["expected_review_required"]:
            raise ValidationArtifactError("accept 기대 판정은 review_required가 될 수 없습니다.")


def freeze_validation_label_manifest(
    label_root: Path,
    baseline_root: Path,
    *,
    created_at: str | None = None,
) -> Path:
    """V2 실행 전 검증 라벨과 V1 기준선 해시를 동결한다."""
    labels_root = _assert_private_root(label_root, LABEL_RELATIVE_ROOT)
    baselines_root = _assert_private_root(baseline_root, BASELINE_RELATIVE_ROOT)
    label_paths = sorted(labels_root.glob("*_validation.json"))
    if not label_paths:
        raise ValidationArtifactError("동결할 검증 라벨이 없습니다.")

    descriptors: list[dict[str, str]] = []
    seen_document_ids: set[str] = set()
    for path in label_paths:
        path = _assert_safe_file(path, labels_root, "validation_label")
        label = json.loads(path.read_text(encoding="utf-8"))
        validate_validation_label(label)
        document_id = label["document"]["document_id"]
        if document_id in seen_document_ids:
            raise ValidationArtifactError("문서별 검증 라벨은 하나여야 합니다.")
        seen_document_ids.add(document_id)
        baseline_path = baselines_root / document_id / "manifest.json"
        baseline = load_v1_baseline_bundle(baseline_path)
        if baseline["document"]["source_sha256"] != label["document"]["source_sha256"]:
            raise ValidationArtifactError("검증 라벨과 V1 기준선의 원문 해시가 다릅니다.")
        descriptors.append({
            "document_id": document_id,
            "path": path.name,
            "sha256": sha256_file(path),
            "baseline_manifest_path": baseline_path.relative_to(baselines_root).as_posix(),
            "baseline_manifest_sha256": sha256_file(baseline_path),
        })

    payload = {
        "schema_version": BASELINE_SCHEMA_VERSION,
        "artifact_kind": "frozen_validation_labels",
        "created_at": created_at or datetime.now(UTC).isoformat(),
        "labels": descriptors,
    }
    manifest_path = labels_root / "validation_label_manifest.json"
    if manifest_path.is_symlink():
        raise ValidationArtifactError("동결 매니페스트에 심볼릭 링크를 사용할 수 없습니다.")
    if manifest_path.exists():
        raise ValidationArtifactError("동결된 검증 라벨 매니페스트는 덮어쓸 수 없습니다.")
    manifest_path.write_bytes(canonical_json_bytes(payload))
    validate_frozen_validation_label_manifest(manifest_path, baselines_root)
    return manifest_path


def validate_frozen_validation_label_manifest(
    manifest_path: Path,
    baseline_root: Path,
) -> None:
    """동결 후 라벨·V1 기준선 변경을 탐지한다."""
    baselines_root = _assert_private_root(baseline_root, BASELINE_RELATIVE_ROOT)
    labels_root = _assert_private_root(manifest_path.parent, LABEL_RELATIVE_ROOT)
    safe_manifest = _assert_safe_file(
        labels_root / manifest_path.name,
        labels_root,
        "validation_label_manifest",
    )
    data = json.loads(safe_manifest.read_text(encoding="utf-8"))
    if data.get("schema_version") != BASELINE_SCHEMA_VERSION:
        raise ValidationArtifactError("검증 라벨 매니페스트 버전이 지원되지 않습니다.")
    if data.get("artifact_kind") != "frozen_validation_labels":
        raise ValidationArtifactError("검증 라벨 매니페스트 종류가 잘못되었습니다.")
    labels = data.get("labels")
    if not isinstance(labels, list) or not labels:
        raise ValidationArtifactError("검증 라벨 매니페스트에는 라벨이 하나 이상 필요합니다.")
    root = labels_root
    document_ids: set[str] = set()
    for descriptor in labels:
        descriptor = _require_mapping(descriptor, "labels[]")
        document_id = _require_nonempty_string(descriptor.get("document_id"), "labels[].document_id")
        if document_id in document_ids:
            raise ValidationArtifactError("검증 라벨 매니페스트의 document_id가 중복됩니다.")
        document_ids.add(document_id)
        label_path = _assert_safe_file(
            root / _relative_json_path(descriptor.get("path"), "labels[].path"),
            root,
            "동결 검증 라벨",
        )
        if sha256_file(label_path) != _require_sha256(descriptor.get("sha256"), "labels[].sha256"):
            raise ValidationArtifactError("동결 검증 라벨의 SHA-256이 달라졌습니다.")
        label = json.loads(label_path.read_text(encoding="utf-8"))
        validate_validation_label(label)
        if label["document"]["document_id"] != document_id:
            raise ValidationArtifactError("동결 검증 라벨의 document_id가 다릅니다.")
        baseline_path = _assert_safe_file(
            baselines_root / _relative_json_path(
                descriptor.get("baseline_manifest_path"), "labels[].baseline_manifest_path"
            ),
            baselines_root,
            "연결된 V1 기준선",
        )
        if sha256_file(baseline_path) != _require_sha256(
            descriptor.get("baseline_manifest_sha256"), "labels[].baseline_manifest_sha256"
        ):
            raise ValidationArtifactError("연결된 V1 기준선의 SHA-256이 달라졌습니다.")
        baseline = load_v1_baseline_bundle(baseline_path)
        if baseline["document"]["source_sha256"] != label["document"]["source_sha256"]:
            raise ValidationArtifactError("동결 검증 라벨과 기준선 원문의 SHA-256이 다릅니다.")
