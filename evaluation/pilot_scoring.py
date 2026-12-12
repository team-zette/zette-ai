"""제한 파일럿용 규칙 출력 어댑터와 기존 검수 항목 회수 집계.

정답에 없는 출력은 미판정으로 보존한다. 폐쇄형 Precision/F1이나 문서 완전성을
인증하지 않으며 기존 평가기의 값 서명과 일대일 매칭만 재사용한다.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import math
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence
import unicodedata

from ai.extraction_normalizer import DEFAULTS, FIELDS
from ai.schedule_title import schedule_title
from evaluation.extraction_metrics import _signature, _valid_response, POLICY_VERSION


ADAPTER_VERSION = "pilot-rule-adapter-1.0.0"
SCOPE_ALIGNMENT_VERSION = "pilot-scope-alignment-1.1.0"


def _evidence_text(value: Any) -> str:
    """인용 범위 비교용 텍스트를 공백·유니코드 차이와 분리해 정규화한다."""
    if not isinstance(value, str):
        return ""
    return "".join(unicodedata.normalize("NFC", value).split())


def _same_evidence_range(left: dict, right: dict) -> bool:
    """같은 위치에서 인용 범위만 달라진 경우를 같은 근거로 본다.

    한쪽 인용이 다른 쪽에 포함되어야 하므로, 같은 날짜가 반복되는 서로 다른
    일정·조건의 인용은 위치가 같아도 연결하지 않는다. 두 정답 후보가 모두
    포함되는 경우에는 호출부가 유일성 검사를 통해 연결을 보류한다.
    """
    quote = _evidence_text(left.get("evidence_quote"))
    other_quote = _evidence_text(right.get("evidence_quote"))
    if not quote or not other_quote:
        return False
    return quote in other_quote or other_quote in quote


def source_image_dimensions(path: Path) -> tuple[int, int] | None:
    """Return raw raster dimensions used by image OCR, without rotating/resizing."""
    try:
        from PIL import Image

        with Image.open(path) as image:
            if image.format not in {"PNG", "JPEG"}:
                return None
            return image.size
    except (OSError, ValueError):
        return None


def _canonical_hwp_section(location: Mapping[str, Any]) -> str | None:
    section = location.get("section")
    if not isinstance(section, str):
        return None
    if location.get("locator_type") == "hwp_section" and section.startswith("BodyText/"):
        return section.removeprefix("BodyText/")
    return section


def _pixel_region(region: Mapping[str, Any], dimensions: tuple[int, int]
                  ) -> tuple[float, float, float, float] | None:
    try:
        x, y, width, height = (float(region[key]) for key in ("x", "y", "width", "height"))
        image_width, image_height = dimensions
    except (KeyError, TypeError, ValueError):
        return None
    if (not all(math.isfinite(value) for value in (x, y, width, height))
            or width <= 0 or height <= 0
            or type(image_width) is not int or type(image_height) is not int
            or image_width <= 0 or image_height <= 0):
        return None
    if region.get("unit") == "percent":
        if x < 0 or y < 0 or x + width > 100 or y + height > 100:
            return None
        x, width = x * image_width / 100, width * image_width / 100
        y, height = y * image_height / 100, height * image_height / 100
    elif region.get("unit") != "pixel":
        return None
    if x < 0 or y < 0 or x + width > image_width + 1 or y + height > image_height + 1:
        return None
    return x, y, width, height


def _same_image_region(left: Any, right: Any,
                       dimensions: tuple[int, int] | None) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    if left.get("unit") == right.get("unit"):
        return left == right
    if dimensions is None:
        return False
    a, b = _pixel_region(left, dimensions), _pixel_region(right, dimensions)
    if a is None or b is None:
        return False

    def contains(outer, inner):
        ox, oy, ow, oh = outer
        ix, iy, iw, ih = inner
        return (ix >= ox - 1 and iy >= oy - 1
                and ix + iw <= ox + ow + 1 and iy + ih <= oy + oh + 1)

    # A precise OCR box may sit inside a broader human-annotated source region.
    # Quote containment and one-to-one matching are still required by the caller.
    return contains(a, b) or contains(b, a)


def rule_candidates_response(candidates: Sequence[dict], paragraphs: Sequence[dict] = ()) -> dict:
    """규칙 후보를 여섯 필드에 연결한다. 정답·외부 문맥은 사용하지 않는다.

    범위 날짜는 기간, 신청/접수 문맥의 명시적 마감·까지 점 날짜는 마감일,
    그 밖의 날짜는 일정 후보로 둔다. 미지원 네 필드는 빈 배열로 남긴다.
    """
    fields = {name: [] for name in FIELDS}
    for candidate in candidates:
        value = candidate.get("normalized_value")
        if not isinstance(value, dict):
            # 정규화할 수 없는 후보는 값 정확도 출력으로 만들지 않는다.
            continue
        indices = candidate.get("input_indices", [candidate.get("input_index")])
        context = " ".join(paragraphs[i].get("text", "") for i in indices
                           if type(i) is int and 0 <= i < len(paragraphs))
        text = candidate.get("source_text", "")
        deadline_context = bool(re.search(r"신청|접수|제출", context)) and bool(
            re.search(r"마감|까지", context))
        is_range = value.get("date_type") == "date_range"
        field = "final_deadlines" if deadline_context and not is_range else "periods"
        prefix = "DL" if field == "final_deadlines" else "PER"
        normalized = {**deepcopy(DEFAULTS[field]), **deepcopy(value)}
        reasons = list(candidate.get("review_reasons", []))
        uncertain = normalized.get("date_type") in {"ambiguous", "conflict", "time_unspecified"}
        if uncertain and not reasons:
            reasons.append("normalization_uncertain")
        item = {
            "item_id": f"{prefix}-{len(fields[field]) + 1:03d}",
            "item_status": "present", "source_value": text,
            "normalized_value": normalized, "evidence_quote": text,
            "source_location": deepcopy(candidate["source_location"]),
            "review_required": bool(reasons) or candidate.get("review_required", False),
            "review_reasons": reasons, "review_note": candidate.get("review_note"),
        }
        title = schedule_title(field, item, context)
        if title is not None:
            item["title"] = title
        fields[field].append(item)
    return {"schema_version": "1.1.0", "fields": fields}


def align_prediction_scopes(label: dict, response: dict | None,
                            scopes: Mapping[str, str], *,
                            image_dimensions: tuple[int, int] | None = None) -> dict[str, str]:
    """평가 주석만 원문 근거·물리 주소로 정렬한다. 값/ID 일치는 사용하지 않는다.

    같은 필드에서 인용 범위가 서로 포함되고 공유 물리 주소가 일치하는 유일한
    후보만 연결한다. 따라서 인용을 날짜 부분으로 줄인 경우에는 값 비교 전에
    같은 근거로 연결되지만, 같은 날짜를 가진 서로 다른 일정·조건은 전체 인용
    범위가 달라 연결되지 않는다. 위치가 없는 부재 판정은 같은 부재 상태의
    범위가 유일할 때만 연결한다.
    이 주석은 모델 입력에 포함하지 않는다.
    """
    if not isinstance(response, dict) or not isinstance(response.get("fields"), dict):
        return {}
    result = {}
    for field in FIELDS:
        for prediction in response["fields"].get(field, []):
            matches = []
            for truth in label["fields"][field]:
                status = prediction.get("item_status")
                if status in {"not_found", "not_applicable", "insufficient_evidence"}:
                    anchored = status == truth.get("item_status")
                else:
                    left = prediction.get("source_location") or {}
                    right = truth.get("source_location") or {}
                    # Physical address is necessary; a global repeated title is not a scope.
                    shared = [key for key in ("page", "paragraph_index", "table_index", "cell", "image_region")
                              if left.get(key) is not None and right.get(key) is not None]
                    conflicts = [key for key in shared if key != "image_region"
                                 and left[key] != right[key]]
                    if "image_region" in shared and not _same_image_region(
                        left["image_region"], right["image_region"], image_dimensions,
                    ):
                        conflicts.append("image_region")
                    left_section, right_section = (_canonical_hwp_section(left), _canonical_hwp_section(right))
                    if (left_section is not None and right_section is not None
                            and left_section != right_section):
                        conflicts.append("section")
                    anchored = bool(shared and not conflicts
                                    and _same_evidence_range(prediction, truth))
                if anchored and truth["item_id"] in scopes:
                    matches.append(scopes[truth["item_id"]])
            if len(set(matches)) == 1:
                result[prediction["item_id"]] = matches[0]
    return result


def _requires_scope(item: dict, field: str) -> bool:
    value = item.get("normalized_value") or {}
    return bool(value.get("dependency_item_ids")) if field == "required_actions" else (
        field == "required_documents" and any(value.get(k) is not None for k in
        ("alternative_group_id", "alternative_bundle_id", "alternative_clause_id")))


def score_known_items(
    label: dict, response: dict | None, *, scopes: Mapping[str, str] | None = None,
    prediction_scopes: Mapping[str, str] | None = None,
    excluded_items: Iterable[str] = (), status: str = "success",
    date_eligible_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """기존 검수 항목의 고정 서명 일대일 회수율을 반환한다.

    관계 범위가 제공되지 않은 출력은 정답 ID와 같아도 같은 범위라고 추측하지
    않는다. 관계 항목 필드는 확인된 매칭 하한과 unknown_scope_count를 보고한다.
    실패 문서의 정답은 분모에 남는다. 추가 출력에는 FP 판정을 하지 않는다.
    """
    if status not in {"success", "failure", "timeout", "missing"}:
        raise ValueError("지원하지 않는 실행 상태입니다.")
    gold = label["fields"]
    scope = dict(scopes) if scopes is not None else {
        i["item_id"]: f"gold:{i['item_id']}" for values in gold.values() for i in values}
    ids = [i["item_id"] for values in gold.values() for i in values]
    if len(ids) != len(set(ids)) or set(scope) != set(ids):
        raise ValueError("모든 고유 정답 ID의 범위가 필요합니다.")
    excluded = set(excluded_items)
    if not excluded <= set(ids):
        raise ValueError("정답에 없는 제외 ID입니다.")
    exclusions = {(field, scope[i["item_id"]]) for field, values in gold.items()
                  for i in values if i["item_id"] in excluded}
    valid = status == "success" and _valid_response(response, semantic=True, allow_empty=True)
    predicted = response["fields"] if valid else {f: [] for f in FIELDS}
    pred_ids = [i["item_id"] for values in predicted.values() for i in values]
    if len(pred_ids) != len(set(pred_ids)):
        raise ValueError("출력 ID가 중복됩니다.")
    pred_scope = dict(prediction_scopes or {}) if valid else {}
    if set(pred_scope) - set(pred_ids):
        raise ValueError("출력에 없는 범위 ID입니다.")
    eligible_override = None if date_eligible_ids is None else set(date_eligible_ids)
    if eligible_override is not None and not eligible_override <= set(ids):
        raise ValueError("정답에 없는 날짜 적격 ID입니다.")
    fields, total_unknown = {}, 0
    for field in FIELDS:
        expected = [i for i in gold[field] if i["item_id"] not in excluded]
        remaining = {i["item_id"]: i for i in predicted[field]
                     if (field, pred_scope.get(i["item_id"])) not in exclusions}
        matches = []
        for truth in sorted(expected, key=lambda i: i["item_id"]):
            signature = _signature(truth, field, gold, scope, exclusions)
            candidates = [i for i in remaining.values()
                          if pred_scope.get(i["item_id"]) == scope[truth["item_id"]]
                          and _signature(i, field, predicted, pred_scope, exclusions) == signature]
            if candidates:
                chosen = min(candidates, key=lambda i: (
                    i.get("evidence_quote") != truth.get("evidence_quote"), i["item_id"]))
                matches.append({"gold_id": truth["item_id"], "prediction_id": chosen["item_id"]})
                del remaining[chosen["item_id"]]
        relation_unresolved = []
        for item in predicted[field]:
            if not _requires_scope(item, field):
                continue
            value = item.get("normalized_value") or {}
            refs = set(value.get("dependency_item_ids", [])) | {item["item_id"]}
            if field == "required_documents":
                for key in ("alternative_group_id", "alternative_bundle_id", "alternative_clause_id"):
                    if value.get(key) is not None:
                        refs.update(other["item_id"] for other in predicted[field]
                                    if (other.get("normalized_value") or {}).get(key) == value[key])
            if refs - set(pred_scope):
                relation_unresolved.append(item["item_id"])
        unresolved = set(relation_unresolved) | {i["item_id"] for i in predicted[field]
                                                 if i["item_id"] not in pred_scope}
        unknown = min(len(expected) - len(matches), len(unresolved))
        total_unknown += unknown
        eligible_dates = [i for i in expected if field in {"periods", "final_deadlines"}
                          and i["item_status"] == "present" and
                          (eligible_override is None or i["item_id"] in eligible_override) and
                          (i.get("normalized_value") or {}).get("date_type") in
                          {"exact_date", "exact_datetime", "date_range", "time_unspecified"}
                          and any((i.get("normalized_value") or {}).get(k) for k in ("start_iso", "end_iso"))]
        eligible_ids = {i["item_id"] for i in eligible_dates}
        date_numerator = sum(m["gold_id"] in eligible_ids for m in matches)
        fields[field] = {
            "numerator": len(matches), "denominator": len(expected),
            "value": len(matches) / len(expected) if expected and not unknown else None,
            "status": "pending_scope_adjudication" if unknown else "measured" if expected else "not_applicable",
            "unknown_scope_count": unknown, "unresolved_prediction_ids": sorted(unresolved),
            "mapped_prediction_count": sum(i["item_id"] in pred_scope for i in predicted[field]),
            "prediction_count": len(predicted[field]),
            "positive_reference_count": sum(i["item_status"] == "present" for i in expected),
            "reference_status_counts": dict(Counter(i["item_status"] for i in expected)),
            "matches": matches,
            "unmatched_gold_ids": [i["item_id"] for i in expected if i["item_id"] not in
                                   {m["gold_id"] for m in matches}],
            "unadjudicated_prediction_ids": sorted(remaining),
            "date_em": {"numerator": date_numerator, "denominator": len(eligible_dates),
                        "value": date_numerator / len(eligible_dates) if eligible_dates and not unknown else None,
                        "unknown_scope_count": min(unknown, len(eligible_dates))},
        }
    return {"metric_policy_version": POLICY_VERSION,
            "scope_alignment_version": SCOPE_ALIGNMENT_VERSION, "fields": fields,
            "unknown_scope_count": total_unknown, "response_schema_valid": bool(valid),
            "denominator": sum(f["denominator"] for f in fields.values()),
            "numerator": sum(f["numerator"] for f in fields.values()),
            "excluded_count": len(excluded),
            "precision": None, "f1": None, "complete_extraction_rate": None,
            "withheld_reason": "불완전 정답의 전체 Precision/F1·완전성 지표는 제한 파일럿에서 미보고",
            "metric_name": "검수된 기존 항목 회수율"}


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    position = (len(values) - 1) * fraction
    lo, hi = math.floor(position), math.ceil(position)
    return values[lo] + (values[hi] - values[lo]) * (position - lo)


def summarize_operational(reports: Sequence[dict]) -> dict[str, dict]:
    """실제 독립 운영 실행만 집계한다. 공유 응답 품질 실행은 지연 비교에서 제외한다."""
    result = {}
    for mode in ("RULE_ONLY", "GEMINI_ONLY", "HYBRID"):
        selected = [r for r in reports if r.get("phase") == "operational"
                    and r.get("performance_evaluation") is True
                    and len(r.get("runs", [])) == 1 and r["runs"][0].get("mode") == mode]
        counts = Counter(r["runs"][0].get("status", "failure") for r in selected)
        elapsed = [r["elapsed_sec"] for r in selected if isinstance(r.get("elapsed_sec"), (int, float))]
        usage_rows = [a.get("usage") for r in selected for a in r.get("attempts", [])]
        usage_complete = bool(selected) and len(usage_rows) == sum(r.get("api_calls", 0) for r in selected)
        tokens = {k: sum(u[k] for u in usage_rows) if usage_complete and all(isinstance(u, dict) and
                  type(u.get(k)) is int for u in usage_rows) else None
                  for k in ("input_tokens", "output_tokens", "thinking_tokens", "total_tokens")}
        costs = [r.get("cost", {}).get("estimated_cost_usd") for r in selected]
        result[mode] = {"documents": len(selected), "success": counts["success"],
            "failure": len(selected) - counts["success"] - counts["timeout"],
            "timeout": counts["timeout"], "p50_sec": _percentile(elapsed, .5),
            "p95_sec": _percentile(elapsed, .95), "percentile_method": "linear_all_attempted_documents",
            "within_180_sec": sum(r["runs"][0].get("status") == "success" and
                                   r.get("elapsed_sec", math.inf) <= 180 for r in selected),
            "api_calls": sum(r.get("api_calls", 0) for r in selected), "tokens": tokens,
            "estimated_cost_usd": sum(costs) if costs and all(type(c) in {int, float} for c in costs) else
                                  0.0 if selected and sum(r.get("api_calls", 0) for r in selected) == 0 else None}
    for mode, row in result.items():
        selected = [r for r in reports if r.get("phase") == "operational"
                    and r.get("performance_evaluation") is True
                    and len(r.get("runs", [])) == 1 and r["runs"][0].get("mode") == mode]
        for edge in ("lower_usd", "upper_usd"):
            values = [r.get("cost_bounds", {}).get(edge) for r in selected]
            row["cost_" + edge] = sum(values) if values and all(type(v) in {int, float} for v in values) else None
        row["token_count_requests"] = sum(r.get("token_count_api_calls", 0) for r in selected)
    return result


def render_pilot_tables(scores_by_mode: Mapping[str, Sequence[dict]], operational_summary: dict) -> str:
    """발표에 재사용 가능한 건수/분모 표를 만든다. 미측정은 N/A로 표시한다."""
    modes = ("RULE_ONLY", "GEMINI_ONLY", "HYBRID")
    lines = ["| 핵심 필드 | A 규칙 | B Gemini | C 결합 |", "|---|---:|---:|---:|"]
    for field in FIELDS:
        values = []
        for mode in modes:
            rows = scores_by_mode.get(mode, [])
            if not rows:
                values.append("N/A")
            else:
                n = sum(r["fields"][field]["numerator"] for r in rows)
                d = sum(r["fields"][field]["denominator"] for r in rows)
                u = sum(r["fields"][field]["unknown_scope_count"] for r in rows)
                values.append(f"{n}/{d}" + (f" (범위 미판정 {u})" if u else ""))
        lines.append("| " + field + " | " + " | ".join(values) + " |")
    for field, label in (("periods", "적격 기존 기간 EM"), ("final_deadlines", "적격 최종 마감일 EM")):
        values = []
        for mode in modes:
            rows = scores_by_mode.get(mode, [])
            n = sum(r["fields"][field]["date_em"]["numerator"] for r in rows)
            d = sum(r["fields"][field]["date_em"]["denominator"] for r in rows)
            values.append(f"{n}/{d}" if rows and d else "N/A (적격 분모 0)" if rows else "N/A")
        lines.append("| " + label + " | " + " | ".join(values) + " |")
    lines += ["", "| 방식 | 성공/실패/시간초과 | 3분 이내 성공 | p50/p95(초) | API 호출 | 입력/출력/생각 토큰 | 비용(USD) |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for mode in modes:
        r = operational_summary.get(mode, {})
        if not r.get("documents"):
            lines.append(f"| {mode} | N/A | N/A | N/A | N/A | N/A | N/A |")
            continue
        times = "/".join("N/A" if r.get(k) is None else f"{r[k]:.3f}" for k in ("p50_sec", "p95_sec"))
        cost = "N/A" if r.get("estimated_cost_usd") is None else f"{r['estimated_cost_usd']:.6f}"
        if cost == "N/A" and r.get("cost_lower_usd") is not None and r.get("cost_upper_usd") is not None:
            cost += f" (요금 구간 {r['cost_lower_usd']:.6f}~{r['cost_upper_usd']:.6f})"
        tokens = "/".join("N/A" if r["tokens"].get(k) is None else str(r["tokens"][k])
                          for k in ("input_tokens", "output_tokens", "thinking_tokens"))
        lines.append(f"| {mode} | {r['success']}/{r['failure']}/{r['timeout']} | "
                     f"{r['within_180_sec']}/{r['documents']} | {times} | {r['api_calls']} | {tokens} | {cost} |")
    lines += ["", "정답 항목 회수 건수의 비교이며 전체 서비스 정확도·전체 원문 완전성을 뜻하지 않는다.",
              "공유 응답 품질 비교의 처리 시간을 독립 B/C 서비스 처리 시간으로 재사용하지 않는다."]
    return "\n".join(lines) + "\n"
