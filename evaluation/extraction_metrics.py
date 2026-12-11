"""사전 고정한 항목 매칭과 추출 품질 집계. 모델 호출·파일 저장은 하지 않는다."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
import unicodedata

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from ai.date_value_utils import canonical_iso
from ai.evaluate_extraction import FIELD_NAMES, normalize_value, to_key
from evaluation.validators.validation_helpers import lint_answer


POLICY_VERSION = "extraction-metrics-1.0.0"
DATE_FIELDS = {"periods", "final_deadlines"}
SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"


class EvaluationInputError(ValueError):
    """평가 라벨·결과의 연결 또는 평가용 주석이 유효하지 않다."""


def _text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).split())


def _canonical(value: Any) -> Any:
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, dict):
        return normalize_value({k: _canonical(v) for k, v in value.items()})
    if isinstance(value, list):
        # 평가 대상 배열은 집합형 속성이다. 중복 개수는 보존한다.
        return sorted((_canonical(v) for v in value), key=to_key)
    return value


def _date(value: Mapping[str, Any]) -> dict[str, Any]:
    result = {k: v for k, v in value.items() if k != "notes"}
    for key in ("start_iso", "end_iso"):
        if isinstance(result.get(key), str):
            result[key] = canonical_iso(result[key])
    result["conflict_values"] = [canonical_iso(v) for v in result["conflict_values"]]
    boundaries = [result.get(k) for k in ("start_iso", "end_iso")]
    if any(isinstance(v, str) and v.endswith("Z") for v in boundaries):
        result.pop("timezone", None)
    return result


def _signature(
    item: dict, field: str, fields: dict, scopes: dict,
    excluded_targets: set[tuple[str, str]],
) -> str:
    value = deepcopy(item["normalized_value"])
    if value is not None:
        value.pop("notes", None)
        if field in DATE_FIELDS:
            value = _date(value)
        elif field == "required_actions":
            reference_fields = {
                other["item_id"]: name for name, values in fields.items() for other in values
            }
            value["dependency_item_ids"] = [
                {"field": reference_fields.get(item_id), "scope": scopes.get(item_id, f"unresolved:{item_id}")}
                for item_id in value["dependency_item_ids"]
                if (reference_fields.get(item_id), scopes.get(item_id)) not in excluded_targets
            ]
            if value["due_date"] is not None:
                value["due_date"] = _date(value["due_date"])
        elif field == "required_documents":
            for key in ("alternative_group_id", "alternative_bundle_id", "alternative_clause_id"):
                group_id = value.get(key)
                if group_id is not None:
                    parent_keys = {
                        "alternative_group_id": (),
                        "alternative_bundle_id": ("alternative_group_id",),
                        "alternative_clause_id": ("alternative_group_id", "alternative_bundle_id"),
                    }[key]
                    value[key] = sorted({
                        scopes.get(other["item_id"], f"unresolved:{other['item_id']}")
                        for other in fields[field]
                        if (other.get("normalized_value") or {}).get(key) == group_id
                        and (field, scopes.get(other["item_id"])) not in excluded_targets
                        and all((other.get("normalized_value") or {}).get(k) == item["normalized_value"].get(k) for k in parent_keys)
                    })
    signature = {"status": item["item_status"], "value": value}
    date_value = value if field in DATE_FIELDS else (value or {}).get("due_date")
    if item["item_status"] == "insufficient_evidence" or (
        date_value is not None and date_value.get("date_type") == "ambiguous"
    ):
        signature["source_value"] = item["source_value"]
    return to_key(_canonical(signature))


@lru_cache(maxsize=8)
def _validator(
    version: str, allow_empty: bool = False, include_document: bool = False,
) -> Draft202012Validator:
    paths = {"1.0.0": "answer_key.schema.json", "1.1.0": "answer_key_v1.1.schema.json"}
    if version not in paths:
        raise EvaluationInputError("지원하지 않는 결과 스키마 버전입니다.")
    schemas = {v: json.loads((SCHEMA_DIR / p).read_text()) for v, p in paths.items()}
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas.values()
    )
    schema = deepcopy(schemas[version])
    schema.pop("$id")
    if not include_document:
        schema["required"] = ["schema_version", "fields"]
        schema["properties"].pop("document")
    if allow_empty:
        for definition in schema["$defs"].values():
            if definition.get("type") == "array":
                definition["minItems"] = 0
    return Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())


def _valid_response(response: Any, *, semantic: bool = False, allow_empty: bool = False) -> bool:
    if not isinstance(response, dict):
        return False
    if not isinstance(response.get("schema_version"), str):
        return False
    try:
        validator = _validator(response.get("schema_version", ""), allow_empty)
    except EvaluationInputError:
        return False
    if not validator.is_valid(response):
        return False
    return not semantic or not lint_answer(
        response, enforce_current_contract=response["schema_version"] == "1.1.0"
    )


def _ratio(numerator: int, denominator: int, unknown: int = 0) -> dict[str, Any]:
    return {
        "numerator": numerator, "denominator": denominator, "unknown": unknown,
        "value": numerator / denominator if denominator and not unknown else None,
        "status": "pending_adjudication" if unknown else "measured" if denominator else "not_applicable",
    }


def _prf(tp: int, fp: int, fn: int) -> dict[str, Any]:
    return {
        "tp": tp, "fp": fp, "fn": fn,
        "precision": _ratio(tp, tp + fp), "recall": _ratio(tp, tp + fn),
        "f1": _ratio(2 * tp, 2 * tp + fp + fn),
    }


def _evidence_key(item: dict) -> str:
    # 위치 설명의 문구는 비교하지 않고 원문 주소와 인용을 비교한다.
    location = {k: v for k, v in item["source_location"].items() if k != "location_note"}
    return to_key({
        "quote": unicodedata.normalize("NFC", item["evidence_quote"] or ""),
        "location": _canonical(location),
    })


def _assessment(outcome: dict, item: dict, matched: dict | None) -> tuple[Any, Any]:
    annotation = outcome.get("assessments", {}).get(item["item_id"], {})
    for key in ("value_supported", "evidence_supported"):
        if annotation.get(key) is not None and type(annotation[key]) is not bool:
            raise EvaluationInputError("근거 판정은 boolean 또는 null이어야 합니다.")
    if annotation and annotation.get("review_status") != "confirmed":
        raise EvaluationInputError("원문 근거 판정은 사람 확인이 필요합니다.")
    value_support = annotation.get("value_supported")
    evidence_support = annotation.get("evidence_supported")
    if matched is not None:
        if value_support is None and item["item_status"] == "present":
            value_support = True
        if evidence_support is None and item["evidence_quote"] is not None and _evidence_key(item) == _evidence_key(matched):
            evidence_support = True
    if evidence_support is True and item["evidence_quote"] is None:
        raise EvaluationInputError("인용 없는 항목에 근거 정답 판정을 부여할 수 없습니다.")
    if evidence_support is True and value_support is False:
        raise EvaluationInputError("값 비지원과 근거 지원 판정이 모순됩니다.")
    return value_support, evidence_support


def _document(case: dict, outcome: dict | None) -> dict:
    label = case["label"]
    gold = label["fields"]
    scopes = case["scopes"]
    all_gold = [item for items in gold.values() for item in items]
    if set(scopes) != {item["item_id"] for item in all_gold}:
        raise EvaluationInputError("모든 정답 항목에 범위 주석이 필요합니다.")
    if any(not isinstance(v, str) or not v.strip() for v in scopes.values()):
        raise EvaluationInputError("항목 범위는 비어 있지 않은 문자열이어야 합니다.")
    for field in FIELD_NAMES:
        field_scopes = [scopes[item["item_id"]] for item in gold[field]]
        if len(field_scopes) != len(set(field_scopes)):
            raise EvaluationInputError("같은 필드의 독립 정답 범위가 중복됩니다.")
    exclusions = case.get("excluded_items", {})
    if set(exclusions) - set(scopes) or any(not isinstance(v, str) or not v.strip() for v in exclusions.values()):
        raise EvaluationInputError("제외 항목에는 존재하는 ID와 사유가 필요합니다.")
    excluded_targets = {
        (field, scopes[item["item_id"]]) for field in FIELD_NAMES for item in gold[field]
        if item["item_id"] in exclusions
    }
    attempts = outcome.get("attempts", []) if outcome else []
    if not isinstance(attempts, list):
        raise EvaluationInputError("attempts는 시간순 응답 배열이어야 합니다.")
    status = outcome["status"] if outcome else "missing"
    if status not in {"success", "failure", "timeout", "missing"}:
        raise EvaluationInputError("지원하지 않는 실행 상태입니다.")
    first_schema = bool(attempts) and _valid_response(attempts[0])
    final_schema = bool(attempts) and _valid_response(attempts[-1])
    success = status == "success" and final_schema and _valid_response(attempts[-1], semantic=True)
    scorable = status == "success" and bool(attempts) and _valid_response(
        attempts[-1], semantic=True, allow_empty=True
    )
    predicted = attempts[-1]["fields"] if scorable else {field: [] for field in FIELD_NAMES}
    pred_scopes = outcome.get("scopes", {}) if outcome else {}
    if any(not isinstance(v, str) or not v.strip() for v in pred_scopes.values()):
        raise EvaluationInputError("출력 항목 범위는 비어 있지 않은 문자열이어야 합니다.")
    predicted_ids = {i["item_id"] for items in predicted.values() for i in items}
    if scorable and (set(pred_scopes) - predicted_ids or set(outcome.get("assessments", {})) - predicted_ids):
        raise EvaluationInputError("출력 주석에 존재하지 않는 항목 ID가 있습니다.")
    result = {
        "document_id": case["document_id"], "status": status,
        "source_sha256": case["source_sha256"], "split": case["split"],
        "effective_success": bool(success), "first_schema_valid": first_schema,
        "final_schema_valid": final_schema, "attempt_count": len(attempts),
        "excluded_items": dict(exclusions), "excluded_predictions": [],
        "fields": {}, "counts": Counter(), "complete": False,
    }
    counts = result["counts"]
    all_correct = True
    for field in FIELD_NAMES:
        excluded_scopes = {scopes[i["item_id"]] for i in gold[field] if i["item_id"] in exclusions}
        expected = [i for i in gold[field] if i["item_id"] not in exclusions]
        actual = []
        for item in predicted[field]:
            if pred_scopes.get(item["item_id"]) in excluded_scopes:
                result["excluded_predictions"].append(item["item_id"])
            else:
                actual.append(item)
        pairs = []
        remaining = {item["item_id"]: item for item in actual}
        for truth in sorted(expected, key=lambda x: x["item_id"]):
            signature = _signature(truth, field, gold, scopes, excluded_targets)
            candidates = [
                item for item in remaining.values()
                if pred_scopes.get(item["item_id"]) == scopes[truth["item_id"]]
                and _signature(item, field, predicted, pred_scopes, excluded_targets) == signature
            ]
            if candidates:
                # 같은 값의 중복은 근거 일치를 우선하고 나머지는 ID 순으로 결정한다.
                selected = min(candidates, key=lambda x: (_evidence_key(x) != _evidence_key(truth), x["item_id"]))
                pairs.append((truth, selected))
                del remaining[selected["item_id"]]
        paired_gold = {g["item_id"] for g, _ in pairs}
        tp, fp, fn = len(pairs), len(actual) - len(pairs), len(expected) - len(pairs)
        result["fields"][field] = {
            **_prf(tp, fp, fn),
            "matches": [{"gold_id": g["item_id"], "prediction_id": p["item_id"]} for g, p in pairs],
            "unmatched_gold": sorted(i["item_id"] for i in expected if i["item_id"] not in paired_gold),
            "unmatched_predictions": sorted(remaining),
        }
        matched = {p["item_id"]: g for g, p in pairs}
        support = {}
        for item in actual:
            supported, grounded = _assessment(outcome, item, matched.get(item["item_id"]))
            support[item["item_id"]] = grounded
            if item["item_status"] == "present":
                counts["output_values"] += 1
                counts["unsupported_values"] += supported is False
                counts["unknown_values"] += supported is None
                all_correct &= supported is True
            if item["evidence_quote"] is not None:
                counts["output_evidence"] += 1
                counts["supported_evidence"] += grounded is True
                counts["unknown_evidence"] += grounded is None
            all_correct &= item["evidence_quote"] is None or grounded is True
        for truth in expected:
            if truth["evidence_quote"] is not None:
                counts["gold_evidence"] += 1
                counts["recovered_evidence"] += any(
                    g["item_id"] == truth["item_id"] and support[p["item_id"]] is True for g, p in pairs
                )
        if field in DATE_FIELDS:
            dates = [g for g in expected if g["item_status"] == "present"]
            counts[f"{field}_gold"] += len(dates)
            counts[f"{field}_correct"] += sum(g["item_status"] == "present" for g, _ in pairs)
        # 값 오류여도 같은 범위의 검토 판정은 비교하되 값 TP에는 더하지 않는다.
        review_pairs = list(pairs)
        for truth in expected:
            if truth["item_id"] in paired_gold:
                continue
            candidates = sorted(
                (p for p in remaining.values() if pred_scopes.get(p["item_id"]) == scopes[truth["item_id"]]),
                key=lambda x: x["item_id"],
            )
            if candidates:
                selected = candidates[0]
                review_pairs.append((truth, selected))
                del remaining[selected["item_id"]]
            else:
                counts["review_fn"] += truth["review_required"]
                counts["review_missing"] += 1
        for truth, item in review_pairs:
            g, p = truth["review_required"], item["review_required"]
            counts["review_tp"] += g and p
            counts["review_fp"] += not g and p
            counts["review_fn"] += g and not p
            counts["review_tn"] += not g and not p
            all_correct &= g == p
        result["fields"][field]["review_matches"] = [
            {"gold_id": g["item_id"], "prediction_id": p["item_id"]} for g, p in review_pairs
        ]
        counts["review_fp"] += sum(p["review_required"] for p in remaining.values())
        all_correct &= fp == 0 and fn == 0
    included = sum(len(items) for items in gold.values()) - len(exclusions)
    result["complete_applicable"] = included > 0
    result["complete"] = bool(success and all_correct and included)
    result["counts"] = dict(counts)
    return result


def evaluate_extractions(
    *, cases: Sequence[dict], outcomes: Sequence[dict], evaluation_origin: str,
    supported_fields: Sequence[str] = tuple(FIELD_NAMES),
) -> dict[str, Any]:
    """확정 라벨과 예정 문서 전체의 실행 결과로 동일 조건의 지표를 계산한다.

    입출력은 schema_guide.md의 평가 계약을 따른다. 반환값은 ID와 집계만 포함하고
    원문·값·인용은 포함하지 않는다. 실제 문서별 상세 결과는 비공개로 관리한다.
    """
    if evaluation_origin not in {"synthetic", "actual"}:
        raise EvaluationInputError("평가 출처는 synthetic 또는 actual이어야 합니다.")
    if not supported_fields or len(set(supported_fields)) != len(supported_fields) or set(supported_fields) - set(FIELD_NAMES):
        raise EvaluationInputError("지원 필드 목록이 잘못되었습니다.")
    case_ids = [c["document_id"] for c in cases]
    outcome_ids = [o["document_id"] for o in outcomes]
    if len(case_ids) != len(set(case_ids)) or len(outcome_ids) != len(set(outcome_ids)):
        raise EvaluationInputError("문서 ID가 중복됩니다.")
    if set(outcome_ids) - set(case_ids):
        raise EvaluationInputError("예정 문서에 없는 실행 결과입니다.")
    by_id = {o["document_id"]: o for o in outcomes}
    documents, excluded = [], []
    for case in sorted(cases, key=lambda c: c["document_id"]):
        if case.get("evaluation_origin") != evaluation_origin:
            raise EvaluationInputError("합성과 실제 라벨을 섞을 수 없습니다.")
        digest = case.get("source_sha256", "")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise EvaluationInputError("원본 SHA-256이 필요합니다.")
        outcome = by_id.get(case["document_id"])
        if outcome is not None and outcome.get("evaluation_origin") != evaluation_origin:
            raise EvaluationInputError("합성과 실제 실행 결과를 섞을 수 없습니다.")
        if outcome is not None and outcome.get("source_sha256") != digest:
            raise EvaluationInputError("정답과 결과의 원본 해시가 다릅니다.")
        if case.get("split") not in {"development", "validation", "locked", "unconfirmed"}:
            raise EvaluationInputError("지원하지 않는 분할입니다.")
        reason = "locked_split" if case["split"] == "locked" else (
            "unconfirmed_split" if case["split"] == "unconfirmed" else
            "unconfirmed_human_review" if case.get("review_status") != "confirmed" else None
        )
        if reason:
            excluded.append({"document_id": case["document_id"], "reason": reason})
            continue
        label = case["label"]
        metadata = label.get("document", {})
        if metadata.get("document_id", case["document_id"]) != case["document_id"] or metadata.get("sha256", digest) != digest:
            raise EvaluationInputError("정답 메타데이터와 평가 문서의 참조가 다릅니다.")
        if evaluation_origin == "actual" and metadata.get("sha256") != digest:
            raise EvaluationInputError("실제 정답에는 원본 SHA-256 참조가 필요합니다.")
        payload = {k: label[k] for k in ("schema_version", "fields")}
        if not _valid_response(payload, semantic=True):
            raise EvaluationInputError("확정 정답의 구조·의미 검증이 실패했습니다.")
        if not _validator(label["schema_version"], include_document=True).is_valid(label):
            raise EvaluationInputError("확정 정답의 문서 메타데이터 검증이 실패했습니다.")
        if any(i["item_status"] == "unverified" for items in payload["fields"].values() for i in items):
            raise EvaluationInputError("unverified는 확정 정답이 될 수 없습니다.")
        documents.append(_document(case, outcome))
    fields = {}
    for field in FIELD_NAMES:
        fields[field] = _prf(*(sum(d["fields"][field][k] for d in documents) for k in ("tp", "fp", "fn")))
    micro = _prf(*(sum(fields[f][k] for f in FIELD_NAMES) for k in ("tp", "fp", "fn")))
    supported = _prf(*(sum(fields[f][k] for f in supported_fields) for k in ("tp", "fp", "fn")))
    f1s = [fields[f]["f1"]["value"] for f in FIELD_NAMES if fields[f]["f1"]["value"] is not None]
    totals = Counter()
    for document in documents:
        totals.update(document["counts"])
    n = len(documents)
    return {
        "policy_version": POLICY_VERSION, "evaluation_origin": evaluation_origin,
        "performance_evaluation": evaluation_origin == "actual" and n > 0,
        "measurement_status": "synthetic_contract_check" if evaluation_origin == "synthetic" else "measured" if n else "no_eligible_documents",
        "planned_documents": len(cases), "evaluated_documents": n, "excluded_documents": excluded,
        "fields": fields, "micro": micro,
        "macro_f1": {"value": sum(f1s) / len(f1s) if f1s else None, "included_fields": len(f1s), "not_applicable_fields": [f for f in FIELD_NAMES if fields[f]["f1"]["value"] is None]},
        "supported_scope": {"fields": list(supported_fields), "micro": supported},
        "date_exact_match": {f: _ratio(totals[f"{f}_correct"], totals[f"{f}_gold"]) for f in sorted(DATE_FIELDS)},
        "evidence_precision": _ratio(totals["supported_evidence"], totals["output_evidence"], totals["unknown_evidence"]),
        "evidence_recall": _ratio(totals["recovered_evidence"], totals["gold_evidence"]),
        "unsupported_value_rate": _ratio(totals["unsupported_values"], totals["output_values"], totals["unknown_values"]),
        "review_required": {**_prf(totals["review_tp"], totals["review_fp"], totals["review_fn"]), "tn": totals["review_tn"], "missing_gold_items": totals["review_missing"]},
        "schema_first": _ratio(sum(d["first_schema_valid"] for d in documents), n),
        "schema_final": _ratio(sum(d["final_schema_valid"] for d in documents), n),
        "failure_rate": _ratio(sum(not d["effective_success"] for d in documents), n),
        "timeouts": sum(d["status"] == "timeout" for d in documents),
        "missing_outcomes": sum(d["status"] == "missing" for d in documents),
        "complete_documents": _ratio(sum(d["complete"] for d in documents), sum(d["complete_applicable"] for d in documents)),
        "documents": documents,
    }
