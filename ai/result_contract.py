"""분석 성공 결과의 coverage와 review_evidence 의미 불변조건.

JSON Schema는 배열 간 참조 무결성을 충분히 표현할 수 없으므로, 이 모듈이
필드·검토 근거·분석 범위 간의 계약을 검사한다. 원문 문자열은 로그에 넣지 않고
항목 식별자와 구조적 오류만 반환한다.
"""

from __future__ import annotations

from copy import deepcopy
from collections.abc import Mapping
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from ai.extraction_errors import OutputValidationError
from ai.contract_schema_loader import (
    CURRENT_CONTRACT_SCHEMA_VERSION,
    CURRENT_RESULT_SCHEMA_VERSION,
    LEGACY_CONTRACT_SCHEMA_VERSION,
    LEGACY_RESULT_SCHEMA_VERSION,
    DEPLOYED_CONTRACT_SCHEMA_VERSION,
    DEPLOYED_RESULT_SCHEMA_VERSION,
    ContractSchemaError,
    load_envelope_schema,
)
from evaluation.validators.validation_helpers import lint_answer


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_SCHEMA_VERSION = CURRENT_CONTRACT_SCHEMA_VERSION
RESULT_SCHEMA_VERSION = CURRENT_RESULT_SCHEMA_VERSION


def public_coverage(document_input: dict[str, Any]) -> dict[str, Any]:
    """모델 입력용 내부 warning link를 제거한 공개 coverage를 반환한다."""
    coverage = document_input.get("coverage") if isinstance(document_input, dict) else None
    if not isinstance(coverage, dict):
        return {"status": "complete", "issues": []}
    status = coverage.get("status")
    issues = coverage.get("issues")
    return {
        "status": status if status in {"complete", "partial"} else "complete",
        "issues": deepcopy(issues) if isinstance(issues, list) else [],
    }


def build_review_evidence(
    fields: dict[str, list[dict[str, Any]]],
    coverage: dict[str, Any],
    *,
    review_sources: Mapping[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """검토 필요 항목의 최소 근거 목록을 구성한다.

    충돌의 복수 근거는 호출자가 원문 복원 단계에서 확인한 ``review_sources``로
    전달한다. 대표 근거는 항상 결과 항목의 인용·위치를 사용하고, 추가 근거는
    중복 없이 보존한다.
    """
    evidence: list[dict[str, Any]] = []
    issues = coverage.get("issues", []) if isinstance(coverage, dict) else []
    for items in fields.values():
        for item in items:
            if item.get("review_required") is not True:
                continue
            item_id = item.get("item_id")
            if not isinstance(item_id, str):
                continue
            if item.get("item_status") == "unverified":
                evidence.append(
                    {
                        "item_id": item_id,
                        "sources": [],
                        "unavailable_ranges": [
                            {
                                "reason": issue.get("reason"),
                                "source_location": deepcopy(issue.get("source_location")),
                            }
                            for issue in issues
                            if isinstance(issue, dict)
                        ],
                    }
                )
                continue
            quote = item.get("evidence_quote")
            location = item.get("source_location")
            if not isinstance(quote, str) or not isinstance(location, dict):
                continue
            primary = {
                "role": "primary",
                "source_value": item.get("source_value"),
                "evidence_quote": quote,
                "source_location": deepcopy(location),
            }
            sources = [primary]
            extras = review_sources.get(item_id, []) if review_sources is not None else []
            if isinstance(extras, list):
                seen = {(primary["evidence_quote"], repr(primary["source_location"]))}
                for source in extras:
                    if not isinstance(source, dict):
                        continue
                    candidate = {
                        "role": "conflicting",
                        "source_value": source.get("source_value"),
                        "evidence_quote": source.get("evidence_quote"),
                        "source_location": deepcopy(source.get("source_location")),
                    }
                    key = (candidate["evidence_quote"], repr(candidate["source_location"]))
                    if (
                        not isinstance(candidate["evidence_quote"], str)
                        or not isinstance(candidate["source_location"], dict)
                        or key in seen
                    ):
                        continue
                    seen.add(key)
                    sources.append(candidate)
            evidence.append(
                {
                    "item_id": item_id,
                    "sources": sources,
                    "unavailable_ranges": [],
                }
            )
    return evidence


def validate_analysis_result_semantics(analysis_result: dict[str, Any]) -> list[str]:
    """coverage·필드·review_evidence의 교차 항목 계약 오류를 반환한다."""
    if not isinstance(analysis_result, dict):
        return ["analysis_result: 객체가 필요함"]
    fields = analysis_result.get("fields")
    coverage = analysis_result.get("coverage")
    review_evidence = analysis_result.get("review_evidence")
    if not isinstance(fields, dict):
        return ["analysis_result.fields: 객체가 필요함"]
    if not isinstance(coverage, dict):
        return ["analysis_result.coverage: 객체가 필요함"]
    if not isinstance(review_evidence, list):
        return ["analysis_result.review_evidence: 배열이 필요함"]

    errors: list[str] = []
    coverage_status = coverage.get("status")
    issues = coverage.get("issues")
    if coverage_status not in {"complete", "partial"}:
        errors.append("coverage.status: complete 또는 partial이어야 함")
    if not isinstance(issues, list):
        errors.append("coverage.issues: 배열이어야 함")
        issues = []
    elif coverage_status == "complete" and issues:
        errors.append("coverage: complete에는 issues가 있으면 안 됨")
    elif coverage_status == "partial" and not issues:
        errors.append("coverage: partial에는 하나 이상의 issue가 필요함")

    items: dict[str, dict[str, Any]] = {}
    duplicate_ids: set[str] = set()
    for field_items in fields.values():
        if not isinstance(field_items, list):
            errors.append("fields: 모든 필드는 배열이어야 함")
            continue
        for item in field_items:
            if not isinstance(item, dict):
                errors.append("fields: 항목은 객체여야 함")
                continue
            item_id = item.get("item_id")
            if not isinstance(item_id, str):
                errors.append("fields: item_id가 필요함")
                continue
            if item_id in items:
                duplicate_ids.add(item_id)
            items[item_id] = item
            if coverage_status == "partial" and item.get("item_status") == "not_found":
                errors.append(f"{item_id}: partial coverage에서는 not_found를 사용할 수 없음")
            if item.get("item_status") == "unverified":
                if item.get("source_value") is not None or item.get("normalized_value") is not None:
                    errors.append(f"{item_id}: unverified는 값을 포함하면 안 됨")
                if item.get("evidence_quote") is not None:
                    errors.append(f"{item_id}: unverified는 인용을 포함하면 안 됨")
                if item.get("review_required") is not True:
                    errors.append(f"{item_id}: unverified는 review_required=true여야 함")
                if "incomplete_coverage" not in item.get("review_reasons", []):
                    errors.append(f"{item_id}: unverified에는 incomplete_coverage가 필요함")
    for item_id in sorted(duplicate_ids):
        errors.append(f"{item_id}: item_id가 중복됨")

    by_item: dict[str, dict[str, Any]] = {}
    for entry in review_evidence:
        if not isinstance(entry, dict):
            errors.append("review_evidence: 항목은 객체여야 함")
            continue
        item_id = entry.get("item_id")
        if not isinstance(item_id, str):
            errors.append("review_evidence: item_id가 필요함")
            continue
        if item_id in by_item:
            errors.append(f"{item_id}: review_evidence가 중복됨")
            continue
        by_item[item_id] = entry
        if item_id not in items:
            errors.append(f"{item_id}: review_evidence가 존재하지 않는 항목을 참조함")

    for item_id, item in items.items():
        entry = by_item.get(item_id)
        review_required = item.get("review_required") is True
        if review_required and entry is None:
            errors.append(f"{item_id}: 검토 필요 항목에는 review_evidence가 필요함")
            continue
        if not review_required and entry is not None:
            errors.append(f"{item_id}: 검토 불필요 항목에는 review_evidence가 있으면 안 됨")
            continue
        if entry is None:
            continue
        sources = entry.get("sources")
        unavailable = entry.get("unavailable_ranges")
        if not isinstance(sources, list) or not isinstance(unavailable, list):
            errors.append(f"{item_id}: sources와 unavailable_ranges는 배열이어야 함")
            continue
        if item.get("item_status") == "unverified":
            if sources:
                errors.append(f"{item_id}: unverified의 sources는 비어 있어야 함")
            if not unavailable:
                errors.append(f"{item_id}: unverified에는 unavailable_ranges가 필요함")
            continue
        if unavailable:
            errors.append(f"{item_id}: 확인 가능한 항목에는 unavailable_ranges가 있으면 안 됨")
        primary = [source for source in sources if isinstance(source, dict) and source.get("role") == "primary"]
        if len(primary) != 1:
            errors.append(f"{item_id}: 대표 근거는 정확히 하나여야 함")
            continue
        primary_source = primary[0]
        if (
            primary_source.get("evidence_quote") != item.get("evidence_quote")
            or primary_source.get("source_location") != item.get("source_location")
        ):
            errors.append(f"{item_id}: 대표 근거가 결과 인용·위치와 일치하지 않음")
        if "conflicting_source" in item.get("review_reasons", []) and len(sources) < 2:
            errors.append(f"{item_id}: conflicting_source에는 복수 근거가 필요함")
    return errors


def _load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"계약 스키마가 객체가 아닙니다: {path.name}")
    return data


def validate_result_envelope(envelope: dict[str, Any]) -> None:
    """현재 성공·실패 봉투를 스키마와 교차 항목 의미 규칙으로 검증한다."""
    if not isinstance(envelope, dict):
        raise OutputValidationError("결과 봉투는 객체여야 합니다.", reason="SCHEMA_MISMATCH")
    status = envelope.get("status")
    answer_schema = _load_json(ROOT / "evaluation" / "schemas" / "answer_key_v1.1.schema.json")
    legacy_answer_schema = _load_json(ROOT / "evaluation" / "schemas" / "answer_key.schema.json")
    current_contract = envelope.get("contract_schema_version") == CONTRACT_SCHEMA_VERSION
    try:
        schema = load_envelope_schema(
            envelope.get("contract_schema_version"),
            envelope.get("result_schema_version"),
            status,
        )
    except ContractSchemaError as exc:
        raise OutputValidationError(str(exc), reason="SCHEMA_MISMATCH") from exc

    answer_id = answer_schema.get("$id")
    registry = Registry()
    if isinstance(answer_id, str):
        registry = registry.with_resource(answer_id, Resource.from_contents(answer_schema))
    legacy_answer_id = legacy_answer_schema.get("$id")
    if isinstance(legacy_answer_id, str):
        registry = registry.with_resource(
            legacy_answer_id,
            Resource.from_contents(legacy_answer_schema),
        )
    validator = Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(envelope), key=lambda error: str(error.path))
    if errors:
        detail = "; ".join(
            f"{'.'.join(map(str, error.absolute_path)) or '$'}: {error.message}"
            for error in errors[:5]
        )
        raise OutputValidationError(
            f"결과 봉투가 계약 스키마와 일치하지 않습니다: {detail}",
            reason="SCHEMA_MISMATCH",
        )
    if status == "success":
        analysis_result = envelope["analysis_result"]
        semantic_errors = lint_answer(
            {"fields": analysis_result["fields"]},
            enforce_current_contract=current_contract,
        )
        if current_contract:
            semantic_errors += validate_analysis_result_semantics(analysis_result)
        if semantic_errors:
            raise OutputValidationError(
                "결과 봉투의 근거 계약을 만족하지 않습니다: "
                + "; ".join(semantic_errors[:5]),
                reason="OUTPUT_VALIDATION_FAILED",
            )


def build_success_envelope(
    *,
    request_context: Mapping[str, Any],
    file_metadata: Mapping[str, Any],
    fields: dict[str, list[dict[str, Any]]],
    document_input: dict[str, Any],
    execution_metadata: Mapping[str, Any],
    review_sources: Mapping[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """복원·검증된 fields를 현재 성공 봉투로 조립한다.

    내부 OCR 연결 정보는 coverage에서 제외한다. 이 함수는 외부 계약이 활성화된
    호출 경로에서만 사용하고, 부분 OCR의 fail-closed 여부는 입력 어댑터가 먼저
    결정한다.
    """
    coverage = public_coverage(document_input)
    envelope = {
        "contract_schema_version": CONTRACT_SCHEMA_VERSION,
        "result_schema_version": RESULT_SCHEMA_VERSION,
        "status": "success",
        "request_context": deepcopy(dict(request_context)),
        "file": deepcopy(dict(file_metadata)),
        "analysis_result": {
            "fields": deepcopy(fields),
            "coverage": coverage,
            "review_evidence": build_review_evidence(
                fields,
                coverage,
                review_sources=review_sources,
            ),
        },
        "execution_metadata": deepcopy(dict(execution_metadata)),
    }
    validate_result_envelope(envelope)
    return envelope


def build_failure_envelope(
    *,
    request_context: Mapping[str, Any],
    file_metadata: Mapping[str, Any],
    error: Mapping[str, Any],
    execution_metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """부분 fields를 섞지 않는 현재 실패 봉투를 조립한다."""
    envelope = {
        "contract_schema_version": CONTRACT_SCHEMA_VERSION,
        "result_schema_version": RESULT_SCHEMA_VERSION,
        "status": "failure",
        "request_context": deepcopy(dict(request_context)),
        "file": deepcopy(dict(file_metadata)),
        "error": deepcopy(dict(error)),
        "execution_metadata": deepcopy(dict(execution_metadata)),
    }
    validate_result_envelope(envelope)
    return envelope


def build_legacy_success_envelope(
    *,
    request_context: Mapping[str, Any],
    file_metadata: Mapping[str, Any],
    fields: dict[str, list[dict[str, Any]]],
    execution_metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """배포 게이트가 닫힌 외부 소비자를 위한 0.1.1/1.0.0 성공 봉투."""
    envelope = {
        "contract_schema_version": LEGACY_CONTRACT_SCHEMA_VERSION,
        "result_schema_version": LEGACY_RESULT_SCHEMA_VERSION,
        "status": "success",
        "request_context": deepcopy(dict(request_context)),
        "file": deepcopy(dict(file_metadata)),
        "analysis_result": {"fields": deepcopy(fields)},
        "execution_metadata": deepcopy(dict(execution_metadata)),
    }
    validate_result_envelope(envelope)
    return envelope


def build_legacy_failure_envelope(
    *,
    request_context: Mapping[str, Any],
    file_metadata: Mapping[str, Any],
    error: Mapping[str, Any],
    execution_metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """배포 게이트가 닫힌 외부 소비자를 위한 0.1.1/1.0.0 실패 봉투."""
    envelope = {
        "contract_schema_version": LEGACY_CONTRACT_SCHEMA_VERSION,
        "result_schema_version": LEGACY_RESULT_SCHEMA_VERSION,
        "status": "failure",
        "request_context": deepcopy(dict(request_context)),
        "file": deepcopy(dict(file_metadata)),
        "error": deepcopy(dict(error)),
        "execution_metadata": deepcopy(dict(execution_metadata)),
    }
    validate_result_envelope(envelope)
    return envelope


def build_deployed_success_envelope(
    *,
    request_context: Mapping[str, Any],
    file_metadata: Mapping[str, Any],
    fields: dict[str, list[dict[str, Any]]],
    execution_metadata: Mapping[str, Any],
    document_title: str | None,
    document_statistics: Mapping[str, int | None],
) -> dict[str, Any]:
    """0.1.2/1.0.0 배포용 성공 응답을 생성한다."""

    metadata = deepcopy(dict(execution_metadata))
    metadata["document_statistics"] = deepcopy(
        dict(document_statistics)
    )

    envelope = {
        "contract_schema_version": DEPLOYED_CONTRACT_SCHEMA_VERSION,
        "result_schema_version": DEPLOYED_RESULT_SCHEMA_VERSION,
        "status": "success",
        "request_context": deepcopy(dict(request_context)),
        "file": deepcopy(dict(file_metadata)),
        "document_title": document_title,
        "analysis_result": {
            "fields": deepcopy(fields),
        },
        "execution_metadata": metadata,
    }

    validate_result_envelope(envelope)
    return envelope


def build_deployed_failure_envelope(
    *,
    request_context: Mapping[str, Any],
    file_metadata: Mapping[str, Any],
    error: Mapping[str, Any],
    execution_metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """0.1.2/1.0.0 배포용 실패 응답을 생성한다."""

    envelope = {
        "contract_schema_version": DEPLOYED_CONTRACT_SCHEMA_VERSION,
        "result_schema_version": DEPLOYED_RESULT_SCHEMA_VERSION,
        "status": "failure",
        "request_context": deepcopy(dict(request_context)),
        "file": deepcopy(dict(file_metadata)),
        "error": deepcopy(dict(error)),
        "execution_metadata": deepcopy(dict(execution_metadata)),
    }

    validate_result_envelope(envelope)
    return envelope