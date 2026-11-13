"""검수된 구조 경계로 분할하고 청크 범위를 원문에 연결한다."""
from collections.abc import Callable
from copy import deepcopy

from preprocessing.input_selection import select_model_input
from preprocessing.text_cleaning import recover_source


def _bounds(start, end):
    return {"start": start, "end": end}


def _range(value, length, *, empty=False):
    if not isinstance(value, dict):
        raise ValueError("문자 범위가 필요합니다.")
    a, b = value.get("start"), value.get("end")
    if not (type(a) is int and type(b) is int and
            0 <= a <= b <= length and (empty or a < b)):
        raise ValueError("유효한 코드 포인트 범위가 필요합니다.")
    return a, b


def _basis(annotation):
    if not isinstance(annotation, dict) or not isinstance(annotation.get("basis"), str) or not annotation["basis"].strip():
        raise ValueError("경계·문맥 주석에 검수 근거가 필요합니다.")


def _hierarchy(document):
    elements = {}
    ancestors = {}
    for e in document["elements"]:
        key, parent = e["element_id"], e["parent_id"]
        if key in elements or (parent is not None and parent not in elements):
            raise ValueError("고유 ID와 부모 우선 순서가 필요합니다.")
        elements[key] = e
        ancestors[key] = [key] + (ancestors[parent] if parent is not None else [])
    return elements, ancestors


def _row_groups(table_id, elements, ancestors):
    """직접 자식 셀의 확인된 격자에서 병합을 가로지르지 않는 행 묶음을 만든다."""
    cells = [e for e in elements.values() if e["parent_id"] == table_id]
    rectangles = []
    for cell in cells:
        grid = cell.get("grid")
        if cell["kind"] != "cell" or not isinstance(grid, dict):
            return None
        if not all(type(grid.get(k)) is int and grid[k] >= minimum for k, minimum in (
                ("row", 0), ("column", 0), ("row_span", 1), ("column_span", 1))):
            return None
        r, c = grid["row"], grid["column"]
        rect = (r, r + grid["row_span"], c, c + grid["column_span"])
        if any(max(r, a) < min(rect[1], b) and max(c, x) < min(rect[3], y)
               for a, b, x, y in rectangles):
            return None
        rectangles.append(rect)
    if not rectangles or [(r[0], r[2]) for r in rectangles] != sorted((r[0], r[2]) for r in rectangles):
        return None
    limits = sorted({0} | {r[0] for r in rectangles} | {r[1] for r in rectangles})
    safe = [n for n in limits if not any(a < n < b for a, b, _, _ in rectangles)]
    groups = []
    for start, end in zip(safe, safe[1:]):
        ids = {cell["element_id"] for cell in cells if start <= cell["grid"]["row"] < end}
        refs = [key for key in elements if ids.intersection(ancestors[key])]
        if refs:
            groups.append((start, end, refs))
    return groups


def chunk_document(cleaned: dict, *, budget: int | None = None,
                   measure: Callable[[str], int] | None = None,
                   template: dict | None = None,
                   annotations: dict | None = None,
                   contexts: dict | None = None) -> dict:
    """정제 결과에서 선택을 재검증하고 청크·제외·보류를 별도 산출한다.

    budget/measure는 직렬화된 청크 전체에 대한 호출자 단위다. 문자 수를 토큰
    수로 가정하지 않는다. 문장 경계와 반복 문맥은 검수 근거가 있는 주석만 쓴다.
    기존 input_selection을 신뢰하지 않고 전달된 template으로 다시 선택한다.
    """
    if cleaned.get("status") == "failure":
        return deepcopy(cleaned)
    if budget is not None and (type(budget) is not int or budget <= 0 or not callable(measure)):
        raise ValueError("양수 예산과 계측 함수가 함께 필요합니다.")
    if measure is not None and not callable(measure):
        raise ValueError("계측 함수가 필요합니다.")
    result = select_model_input(cleaned, template=template)
    document = result["document"]
    elements, ancestors = _hierarchy(document)
    views = {v["source"]["element_id"]: v for v in result["views"]}
    selections = {e["source"]["element_id"]: e for e in result["input_selection"]["entries"]}
    annotations, contexts = annotations or {}, contexts or {}
    if (not annotations.keys() <= views.keys() or
            not contexts.keys() <= {k for k, e in elements.items() if e["parent_id"] is None}):
        raise ValueError("주석은 현재 문서의 요소만 참조해야 합니다.")
    boundaries = {}
    for key, annotation in annotations.items():
        if selections[key]["role"] == "deferred":
            continue  # 손상된 뷰의 경계·NFC 단위를 읽거나 분할하지 않는다.
        _basis(annotation)
        text = views[key]["output"].get("cleaned_text")
        if not isinstance(text, str):
            raise ValueError("문자열 미확보 요소에 경계를 지정할 수 없습니다.")
        offsets = annotation.get("sentence_boundaries", [])
        if (not isinstance(offsets, list) or any(type(n) is not int or not 0 < n < len(text) for n in offsets) or
                offsets != sorted(set(offsets))):
            raise ValueError("문장 경계는 정렬된 고유 내부 문자 오프셋이어야 합니다.")
        protected = [_range(r, len(text)) for r in annotation.get("protected_ranges", [])]
        protected += [(s["cleaned_range"]["start"], s["cleaned_range"]["end"])
                      for s in views[key]["output"].get("segments", []) if s["operation"] == "replace"]
        boundaries[key] = [0] + [n for n in offsets if not any(a < n < b for a, b in protected)] + [len(text)]
    order = {key: index for index, key in enumerate(elements)}
    for key, context in contexts.items():
        _basis(context)
        ids = context.get("element_ids")
        if (not isinstance(ids, list) or len(set(ids)) != len(ids) or
                document["order_status"] != "reported"):
            raise ValueError("확인된 읽기 순서와 중복 없는 문맥 참조가 필요합니다.")
        for ref in ids:
            if ref not in views or selections[ref]["role"] != "body":
                raise ValueError("문맥은 사용 가능한 원본 문자열을 참조해야 합니다.")
            if key in ancestors[ref] and elements[key]["kind"] == "table":
                continue  # 행 분할 시 앞선 행의 머리말인지 추가 확인한다.
            if elements[ref]["kind"] != "heading" or order[ref] >= order[key]:
                raise ValueError("문맥은 앞선 제목 또는 해당 표의 검수된 머리말이어야 합니다.")

    chunks, deferred = [], []
    excluded = [deepcopy(e) for e in selections.values() if e["role"] == "excluded"]

    def defer(key, bounds, reason):
        evidence = None
        if bounds is not None and bounds["start"] < bounds["end"]:
            evidence = recover_source(result, document_id=result["document_id"], element_id=key, cleaned_range=bounds)
        deferred.append({"source": deepcopy(views[key]["source"]), "view_range": deepcopy(bounds),
                         "reason": reason, "evidence": evidence})

    for key, selection in selections.items():
        if selection["role"] == "deferred":
            defer(key, selection["cleaned_range"], "mapping_unavailable")

    def part(key, bounds, role="body"):
        return {"role": role, "source": deepcopy(views[key]["source"]), "view_range": deepcopy(bounds)}

    def full_parts(refs):
        return [part(k, selections[k]["cleaned_range"]) for k in refs
                if k in selections and selections[k]["role"] == "body"]

    def context_parts(target, body, row_start=None):
        body_ids = {p["source"]["element_id"] for p in body}
        parts = []
        for ref in contexts.get(target, {}).get("element_ids", []):
            if ref in body_ids:
                continue
            if target in ancestors[ref]:
                cell = next((elements[k] for k in ancestors[ref] if elements[k]["parent_id"] == target), None)
                grid = cell.get("grid") if cell else None
                if row_start is None or grid is None or grid["row"] + grid["row_span"] > row_start:
                    continue
            parts.append(part(ref, selections[ref]["cleaned_range"], "context"))
        return parts

    def serialize(body, refs, target, table_slice=None):
        context = context_parts(target, body, table_slice["row_range"]["start"]
                                if table_slice and table_slice["row_range"] else None)
        parts, strings, cursor = [], [], 0

        def add(text, source_part):
            nonlocal cursor
            if not text:
                return
            parts.append({**source_part, "chunk_range": _bounds(cursor, cursor + len(text))})
            strings.append(text)
            cursor += len(text)

        synthetic = {"role": "synthetic", "source": None, "view_range": None}
        if table_slice is not None:
            add("[표]\n", synthetic)
        for index, p in enumerate(context + body):
            if index:
                add("\n", synthetic)
            bounds = p["view_range"]
            text = views[p["source"]["element_id"]]["output"]["cleaned_text"]
            add(text[bounds["start"]:bounds["end"]], p)
        text = "".join(strings)
        size = measure(text) if measure is not None else None
        if measure is not None and (type(size) is not int or size < 0):
            raise ValueError("계측 함수는 0 이상의 정수를 반환해야 합니다.")
        structure = set(refs)
        for p in context + body:
            structure.update(ancestors[p["source"]["element_id"]])
        return {"text": text, "parts": parts, "structure_refs": [k for k in elements if k in structure],
                "table_slice": table_slice, "measured_size": size,
                "budget_status": "not_measured" if budget is None else "within_budget" if size <= budget else "exceeded"}

    def fits(chunk):
        return chunk["budget_status"] != "exceeded"

    def emit(chunk):
        chunk["chunk_id"] = f"chunk_{len(chunks)}"
        chunks.append(chunk)

    roots = [e for e in elements.values() if e["parent_id"] is None]
    for root in roots:
        key = root["element_id"]
        refs = [k for k in elements if key in ancestors[k]]
        body = full_parts(refs)
        if not body:
            continue
        is_table = root["kind"] == "table"
        table_slice = {"table_id": key, "row_range": None} if is_table else None
        if is_table and any(k in selections and selections[k]["role"] == "deferred" for k in refs):
            for p in body:
                defer(p["source"]["element_id"], p["view_range"], "incomplete_table")
            continue
        whole = serialize(body, refs, key, table_slice)
        if fits(whole):
            emit(whole)
            continue
        if is_table:
            groups = _row_groups(key, elements, ancestors)
            if groups is None:
                for p in body:
                    defer(p["source"]["element_id"], p["view_range"], "unconfirmed_table_grid")
                continue
            # 각 행 묶음에는 해당 셀의 중첩 구조도 함께 포함한다.
            for start, end, group_refs in groups:
                group_body = full_parts(group_refs)
                if not group_body:
                    continue
                row_chunk = serialize(group_body, [key] + group_refs, key,
                                      {"table_id": key, "row_range": _bounds(start, end)})
                if fits(row_chunk):
                    emit(row_chunk)
                else:
                    for p in group_body:
                        defer(p["source"]["element_id"], p["view_range"], "table_row_over_budget")
        else:
            # 최상위 제목·문단은 독립 단위다. 다른 요소의 의미상 인접성을 추정하지 않는다.
            for p in body:
                ref = p["source"]["element_id"]
                limits = boundaries.get(ref, [0, p["view_range"]["end"]])
                pending = None
                for start, end in zip(limits, limits[1:]):
                    bounds = _bounds(start, end)
                    atom = serialize([part(ref, bounds)], ancestors[ref], key)
                    if not fits(atom):
                        if pending:
                            emit(pending)
                            pending = None
                        defer(ref, bounds, "no_safe_boundary_within_budget")
                        continue
                    if pending:
                        prior = next(x for x in pending["parts"] if x["role"] == "body")
                        combined = serialize([part(ref, _bounds(prior["view_range"]["start"], end))], ancestors[ref], key)
                        if fits(combined):
                            pending = combined
                        else:
                            emit(pending)
                            pending = atom
                    else:
                        pending = atom
                if pending:
                    emit(pending)
    result["chunking"] = {"chunking_schema_version": "0.1.0", "budget": budget,
                          "retained_element_ids": list(elements), "chunks": chunks,
                          "excluded": excluded, "deferred": deferred,
                          "ready_for_model": budget is not None and not deferred and bool(chunks),
                          "has_unprocessed_ranges": bool(deferred),
                          "document_not_found_allowed": False}
    _validate_coverage(result)
    return result


def _validate_coverage(result):
    """비어 있지 않은 정제 범위는 body/승인 제외/보류에 정확히 한 번 속한다."""
    coverage = {v["source"]["element_id"]: [] for v in result["views"]}
    output = result["chunking"]
    for chunk in output["chunks"]:
        for p in chunk["parts"]:
            if p["role"] == "body":
                coverage[p["source"]["element_id"]].append(p["view_range"])
    for item in output["excluded"]:
        coverage[item["source"]["element_id"]].append(item["cleaned_range"])
    for item in output["deferred"]:
        if item["view_range"] is not None:
            coverage[item["source"]["element_id"]].append(item["view_range"])
    for view in result["views"]:
        output = view.get("output")
        text = output.get("cleaned_text") if isinstance(output, dict) else None
        if not isinstance(text, str):
            continue
        cursor = 0
        for bounds in sorted(coverage[view["source"]["element_id"]], key=lambda r: r["start"]):
            a, b = _range(bounds, len(text), empty=True)
            if a != cursor:
                raise ValueError("청크 본문 범위의 누락 또는 중복입니다.")
            cursor = b
        if cursor != len(text):
            raise ValueError("청크 본문 범위가 원문 뷰 전체를 덮지 않습니다.")


def recover_chunk(result: dict, *, document_id: str, chunk_id: str,
                  chunk_range: dict[str, int]) -> dict:
    """청크 한 source part의 선택만 원문으로 복원하며 합성 구간은 거부한다."""
    def failure(status):
        return {"status": status, "source": None, "role": None, "evidence_quote": None}
    if result.get("document_id") != document_id:
        return failure("source_mismatch")
    chunks = [c for c in result["chunking"]["chunks"] if c["chunk_id"] == chunk_id]
    if len(chunks) != 1:
        return failure("source_mismatch")
    chunk = chunks[0]
    try:
        start, end = _range(chunk_range, len(chunk["text"]))
    except ValueError:
        return failure("invalid_selection")
    views = {v["source"]["element_id"]: v for v in result["views"]}
    cursor = 0
    try:
        for p in chunk["parts"]:
            a, b = _range(p["chunk_range"], len(chunk["text"]))
            if a != cursor:
                raise ValueError
            cursor = b
            if p["role"] == "synthetic":
                if p["source"] is not None or p["view_range"] is not None:
                    raise ValueError
            elif p["role"] in {"body", "context"}:
                view = views[p["source"]["element_id"]]
                if p["source"] != view["source"] or p["source"]["document_id"] != document_id:
                    raise ValueError
                text = view["output"]["cleaned_text"]
                x, y = _range(p["view_range"], len(text))
                if chunk["text"][a:b] != text[x:y]:
                    raise ValueError
            else:
                raise ValueError
        if cursor != len(chunk["text"]):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return failure("invalid_chunk_mapping")
    selected = [p for p in chunk["parts"] if max(start, p["chunk_range"]["start"]) < min(end, p["chunk_range"]["end"])]
    if any(p["role"] == "synthetic" for p in selected):
        return failure("synthetic_content")
    if len(selected) != 1:
        return failure("multiple_parts")
    p = selected[0]
    offset = p["view_range"]["start"] - p["chunk_range"]["start"]
    evidence = recover_source(result, document_id=document_id,
                              element_id=p["source"]["element_id"],
                              cleaned_range=_bounds(start + offset, end + offset))
    return {**evidence, "source": deepcopy(p["source"]), "role": p["role"]}
