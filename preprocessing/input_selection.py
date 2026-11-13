"""검수한 반복 머리말·꼬리말만 제외하는 원문 보존 입력 선택."""
from copy import deepcopy
import math

from preprocessing.text_cleaning import recover_source, validate_mapping


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _validate_template(template):
    if (not isinstance(template, dict) or template.get("reviewed") is not True or
            not isinstance(template.get("template_id"), str) or not template["template_id"] or
            not isinstance(template.get("review_basis"), str) or not template["review_basis"].strip()):
        raise ValueError("제외에는 식별자와 검수 근거가 있는 승인 템플릿이 필요합니다.")
    rules = template.get("rules")
    if not isinstance(rules, list):
        raise ValueError("템플릿 규칙 목록이 필요합니다.")
    ids = set()
    for rule in rules:
        if (not isinstance(rule, dict) or not isinstance(rule.get("rule_id"), str) or
                not rule["rule_id"] or rule["rule_id"] in ids or
                rule.get("meaning_free") is not True or
                not isinstance(rule.get("cleaned_text"), str) or not rule["cleaned_text"].strip() or
                rule.get("edge") not in {"top", "bottom"} or
                not _positive(rule.get("fraction")) or rule["fraction"] > 0.5):
            raise ValueError("중복 없는 규칙 ID·검수된 무의미 문구·상하단 영역이 필요합니다.")
        ids.add(rule["rule_id"])


def _page_in_band(element, surfaces, rule):
    """삭제된 가장자리 공백도 포함한 원본 요소 전체 영역을 확인한다."""
    cursor = 0
    pages = set()
    spans = element["source_spans"]
    if not spans:
        return None
    for span in spans:
        bounds = span.get("text_range") or {}
        start, end = bounds.get("start"), bounds.get("end")
        if not (type(start) is int and type(end) is int and
                start == cursor and start < end <= len(element["text"])):
            return None
        cursor = end
        pos = span.get("position") or {}
        page = pos.get("page")
        surface = surfaces.get(pos.get("surface_id"))
        region = pos.get("region")
        if (type(page) is not int or page < 1 or not surface or
                surface.get("kind") != "page" or type(surface.get("page")) is not int or
                surface.get("page") != page or
                surface.get("unit") not in {"point", "pixel"} or
                not _positive(surface.get("width")) or not _positive(surface.get("height")) or
                not isinstance(region, dict)):
            return None
        x, y = region.get("x"), region.get("y")
        w, h = region.get("width"), region.get("height")
        if (not all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in (x, y)) or
                not _positive(w) or not _positive(h) or
                x + w > surface["width"] or y + h > surface["height"]):
            return None
        boundary = surface["height"] * rule["fraction"]
        if rule["edge"] == "top" and y + h > boundary:
            return None
        if rule["edge"] == "bottom" and y < surface["height"] - boundary:
            return None
        pages.add(page)
    if cursor != len(element["text"]) or len(pages) != 1:
        return None
    return next(iter(pages))


def select_model_input(cleaned: dict, *, template: dict | None = None,
                       enabled: bool = True) -> dict:
    """동일 실행의 원문·뷰를 보존하고 input_selection에 전체 요소 선택을 추가한다.

    template은 호출자가 해당 문서에 적용하기로 선택한 검수 완료 양식이다.
    문자열/레이아웃으로 양식을 자동 판별하지 않는다. 모델 직렬화·청킹은 수행하지 않는다.
    """
    if cleaned.get("status") == "failure":
        return deepcopy(cleaned)
    if enabled and template is not None:
        _validate_template(template)
    result = deepcopy(cleaned)
    document = result["document"]
    elements = {e["element_id"]: e for e in document["elements"]}
    surfaces = {s["surface_id"]: s for s in document["surfaces"]}
    if len(elements) != len(document["elements"]) or len(surfaces) != len(document["surfaces"]):
        raise ValueError("원본 요소와 좌표계 ID는 고유해야 합니다.")
    entries = []
    seen = set()
    eligible = {}
    rules = template["rules"] if enabled and template is not None else []
    candidates = {r["rule_id"]: [] for r in rules}
    for view in result["views"]:
        source = view["source"]
        key = source["element_id"]
        if (source.get("document_id") != result["document_id"] or
                key not in elements or key in seen or elements[key]["text"] is None):
            raise ValueError("정제 뷰의 원본 참조가 유일하지 않거나 일치하지 않습니다.")
        seen.add(key)
        output = view.get("output")
        text = output.get("cleaned_text") if isinstance(output, dict) else None
        bounds = {"start": 0, "end": len(text)} if isinstance(text, str) else None
        entry = {"source": deepcopy(source), "cleaned_range": bounds,
                 "role": "body" if text else "empty", "exclusion": None, "note": None}
        entries.append(entry)
        element = elements[key]
        try:
            validate_mapping(view, element)
        except ValueError:
            entry.update(role="deferred", note="정제 매핑을 확인할 수 없어 입력에서 보류한다.")
            continue
        eligible[key] = entry
        if (not text or view["output"]["issues"] or document["file_type"] != "pdf" or
                element["kind"] not in {"heading", "paragraph"} or element["parent_id"] is not None):
            continue
        for rule in rules:
            if text != rule["cleaned_text"]:
                continue
            page = _page_in_band(element, surfaces, rule)
            if page is not None:
                candidates[rule["rule_id"]].append((key, page))
    if seen != {key for key, e in elements.items() if e["text"] is not None}:
        raise ValueError("원본 문자열 요소에 대응하는 정제 뷰가 누락됐습니다.")
    for rule in rules:
        matches = candidates[rule["rule_id"]]
        pages = sorted({page for _, page in matches})
        if len(pages) < 2:
            continue
        for key, _ in matches:
            entry = eligible[key]
            if entry["role"] == "excluded":
                continue  # 여러 규칙이 겹치면 템플릿의 첫 규칙만 적용한다.
            evidence = recover_source(result, document_id=result["document_id"],
                                      element_id=key, cleaned_range=entry["cleaned_range"])
            if evidence["status"] != "mapped" or evidence["mapping_precision"] != "exact":
                continue
            entry.update(role="excluded", exclusion={
                "template_id": template["template_id"], "rule_id": rule["rule_id"],
                "review_basis": template["review_basis"], "rule": deepcopy(rule),
                "confirmed_pages": pages, "evidence": evidence,
            })
    result["input_selection"] = {"selection_version": "0.1.0", "enabled": bool(enabled),
                                 "template_id": template["template_id"] if rules else None,
                                 "entries": entries}
    return result
