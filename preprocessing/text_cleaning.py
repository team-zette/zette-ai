"""원문 코드 포인트 범위를 추적하는 정제와 근거 복원.

전체 원문·정제본은 실행 중 메모리 산출물이다. 저장이나 로깅은 수행하지 않는다.
"""
from copy import deepcopy
import re
import unicodedata


RULES = ("line_endings", "nfc", "horizontal_space", "trailing_space", "blank_lines")
HORIZONTAL = re.compile(r"[ \t\u00a0]+")
SUSPECT_CHARACTERS = "\ufffd\x00\u200b\ufeff"


def _range(start, end):
    return {"start": start, "end": end}


def _reference_text(raw, mode):
    text = unicodedata.normalize("NFC", raw.replace("\r\n", "\n").replace("\r", "\n"))
    if mode == "preserve":
        return text
    lines = []
    for line in text.split("\n"):
        indent = re.match(r"[ \t\u00a0]*", line).group()
        line = indent + HORIZONTAL.sub(" ", line[len(indent):])
        lines.append(line.rstrip(" \t\u00a0"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def _nfc_unit(text, start, end, normalized):
    """독립적으로 정규화 가능한 불변 접두·접미부는 copy로 남긴다."""
    original = text[start:end]
    left = 0
    while left < min(len(original), len(normalized)) and original[left] == normalized[left]:
        left += 1
    right = 0
    while (right < min(len(original), len(normalized)) - left and
           original[-1 - right] == normalized[-1 - right]):
        right += 1
    source_end = len(original) - right
    target_end = len(normalized) - right
    if unicodedata.normalize("NFC", original[left:source_end]) == normalized[left:target_end]:
        return start + left, start + source_end, normalized[left:target_end]
    return start, end, normalized


def _nfc_edits(text):
    """정준 분해의 선두 결합 클래스와 경계 합성으로 NFC 단위를 확인한다."""
    # NFC 경계는 한글 L/V/T처럼 결합 클래스 0끼리도 합성될 수 있다.
    start = 0
    for index in range(1, len(text)):
        char = text[index]
        if unicodedata.combining(unicodedata.normalize("NFD", char)[0]):
            continue
        previous = text[start:index]
        normalized = unicodedata.normalize("NFC", previous)
        current = unicodedata.normalize("NFC", char)
        if unicodedata.normalize("NFC", normalized + current) == normalized + current:
            if previous != normalized:
                yield _nfc_unit(text, start, index, normalized)
            start = index
    if text:
        tail = text[start:]
        normalized = unicodedata.normalize("NFC", tail)
        if tail != normalized:
            yield _nfc_unit(text, start, len(text), normalized)


def _mapped_text(raw, mode):
    # 각 출력 문자는 소비한 최초 원문 구간을 갖는다. NFC가 늘린 문자들은
    # 같은 원문 구간을 공유하므로 최종 매핑에서 하나의 replace가 된다.
    characters = [(char, index, index + 1) for index, char in enumerate(raw)]
    events = {rule: [] for rule in RULES}

    def apply(rule, edits):
        nonlocal characters
        result = []
        cursor = 0
        for start, end, replacement in edits:
            original = characters[start:end]
            if "".join(item[0] for item in original) == replacement:
                continue
            result.extend(characters[cursor:start])
            left, right = original[0][1], original[-1][2]
            events[rule].append((left, right))
            result.extend((char, left, right) for char in replacement)
            cursor = end
        result.extend(characters[cursor:])
        characters = result

    apply("line_endings", [(m.start(), m.end(), "\n")
                           for m in re.finditer(r"\r\n?", raw)])
    text = "".join(item[0] for item in characters)
    apply("nfc", _nfc_edits(text))
    if mode == "prose":
        text = "".join(item[0] for item in characters)
        edits = []
        line_start = 0
        for line in text.split("\n"):
            indent = re.match(r"[ \t\u00a0]*", line).end()
            edits.extend((line_start + m.start(), line_start + m.end(), " ")
                         for m in HORIZONTAL.finditer(line, indent))
            line_start += len(line) + 1
        apply("horizontal_space", edits)
        text = "".join(item[0] for item in characters)
        apply("trailing_space", [(m.start(), m.end(), "")
                                 for m in re.finditer(r"[ \t\u00a0]+(?=\n|$)", text)])
        text = "".join(item[0] for item in characters)
        apply("blank_lines", [(m.start(), m.end(), "\n\n")
                              for m in re.finditer(r"\n{3,}", text)])

    segments = []
    cursors = dict.fromkeys(RULES, 0)
    source_cursor = cleaned_cursor = 0

    def append(start, end, text):
        nonlocal cleaned_cursor
        original = raw[start:end]
        rules = []
        for rule in RULES:
            intervals = events[rule]
            cursor = cursors[rule]
            while cursor < len(intervals) and intervals[cursor][1] <= start:
                cursor += 1
            cursors[rule] = cursor
            if cursor < len(intervals) and intervals[cursor][0] < end:
                rules.append(rule)
        operation = "copy" if original == text else "replace" if text else "delete"
        if operation == "copy":
            rules = []
        elif operation == "delete":
            # 앞선 공백 축약은 최종 삭제 결과에 필요하지 않다.
            rules = ["trailing_space"]
        segment = {"operation": operation, "rules": rules,
                   "source_range": _range(start, end),
                   "cleaned_range": _range(cleaned_cursor, cleaned_cursor + len(text))}
        if operation == "copy" and segments and segments[-1]["operation"] == "copy":
            segments[-1]["source_range"]["end"] = end
            segments[-1]["cleaned_range"]["end"] = cleaned_cursor + len(text)
        else:
            segments.append(segment)
        cleaned_cursor += len(text)

    index = 0
    while index < len(characters):
        char, start, end = characters[index]
        if source_cursor < start:
            append(source_cursor, start, "")
        pieces = [char]
        index += 1
        while index < len(characters) and characters[index][1] < end:
            char, _, right = characters[index]
            pieces.append(char)
            end = max(end, right)
            index += 1
        append(start, end, "".join(pieces))
        source_cursor = end
    if source_cursor < len(raw):
        append(source_cursor, len(raw), "")
    return "".join(item[0] for item in characters), segments


def _issues(raw):
    return [{"code": "text_corruption_suspected", "source_range": _range(i, i + 1)}
            for i, char in enumerate(raw)
            if char in SUSPECT_CHARACTERS or
            (unicodedata.category(char) in {"Cc", "Cs"} and char not in "\t\r\n")]


def _context(basis, *, prose=False):
    if basis is None and not prose:
        return {"whitespace_mode": "preserve", "basis": None}
    if not isinstance(basis, str) or not basis.strip():
        raise ValueError("일반 문장 정제에는 비어 있지 않은 검수 근거가 필요합니다.")
    return {"whitespace_mode": "prose", "basis": basis}


def _make_view(element, document_id, context):
    raw = element["text"]
    clean, segments = _mapped_text(raw, context["whitespace_mode"])
    return {"source": {"document_id": document_id, "element_id": element["element_id"]},
            "context": deepcopy(context),
            "output": {"cleaned_text": clean, "mapping_status": "complete",
                       "mapping_note": None, "segments": segments, "issues": _issues(raw)}}


def clean_document(document: dict, *, document_id: str,
                   prose_contexts: dict[str, str] | None = None) -> dict:
    """공통 원문과 별도 정제 뷰를 반환한다. document_id는 실행별 고유 키다.

    prose_contexts는 검수한 요소 ID → 일반 문장 판정 근거다. 미지정 요소의
    정렬은 보존한다. 파서 실패는 기존 형태 그대로 복사해 전달한다.
    """
    if document.get("status") == "failure":
        return deepcopy(document)
    if not isinstance(document_id, str) or not document_id.strip():
        raise ValueError("실행 범위의 문서 ID가 필요합니다.")
    original = deepcopy(document)
    elements = original["elements"]
    ids = [element["element_id"] for element in elements]
    if len(set(ids)) != len(ids):
        raise ValueError("중복된 원문 요소 ID입니다.")
    contexts = prose_contexts or {}
    text_ids = {e["element_id"] for e in elements if isinstance(e["text"], str)}
    if not contexts.keys() <= text_ids:
        raise ValueError("일반 문장 문맥은 존재하는 문자열 요소만 지정할 수 있습니다.")
    views = []
    for element in elements:
        if element["text"] is None:
            continue
        context = _context(contexts.get(element["element_id"]),
                           prose=element["element_id"] in contexts)
        view = _make_view(element, document_id, context)
        view = repair_mapping(view, element, document_id=document_id)
        views.append(view)
    return {"document_id": document_id, "document": original,
            "cleaning_rules_version": "0.1.0", "mapping_version": "0.1.0",
            "views": views}


def validate_mapping(view: dict, element: dict) -> None:
    """손상·유실된 매핑을 거부한다. 실패 메시지에 원문을 포함하지 않는다."""
    try:
        raw = element["text"]
        context = view["context"]
        mode = context["whitespace_mode"]
        if mode not in {"prose", "preserve"}:
            raise ValueError
        if mode == "prose":
            _context(context["basis"], prose=True)
        output = view["output"]
        if (view["source"]["element_id"] != element["element_id"] or
                output["mapping_status"] != "complete" or output["mapping_note"] is not None or
                output["issues"] != _issues(raw)):
            raise ValueError
        clean, segments = _mapped_text(raw, mode)
        # 전체 규칙의 독립 참조 계산과 최초 원문에 재연결한 매핑 모두 확인한다.
        if (clean != _reference_text(raw, mode) or output["cleaned_text"] != clean or
                output["segments"] != segments):
            raise ValueError
        for segment in output["segments"]:
            for key in ("source_range", "cleaned_range"):
                if not all(type(segment[key][edge]) is int for edge in ("start", "end")):
                    raise ValueError
        source_cursor = cleaned_cursor = 0
        for segment in segments:
            source, target = segment["source_range"], segment["cleaned_range"]
            if (source["start"] != source_cursor or target["start"] != cleaned_cursor or
                    source["end"] <= source_cursor or target["end"] < cleaned_cursor):
                raise ValueError
            source_cursor, cleaned_cursor = source["end"], target["end"]
        if source_cursor != len(raw) or cleaned_cursor != len(clean):
            raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("원문과 정제 매핑의 정합성을 확인할 수 없습니다.") from None


def repair_mapping(view: dict, element: dict, *, document_id: str) -> dict:
    """원문에서 매핑을 재구성한다. 이전 정제 문자열과 다르면 사용 금지한다.

    반환값의 mapping_status가 unavailable이면 분할·추출 입력으로 사용하지 않는다.
    입력 뷰는 바꾸지 않으며 새로 정제된 문자열에 옛 선택 범위를 이식하지 않는다.
    """
    candidate = deepcopy(view)
    try:
        if view["source"] != {"document_id": document_id, "element_id": element["element_id"]}:
            raise ValueError
        validate_mapping(view, element)
        return candidate
    except (KeyError, TypeError, ValueError):
        pass
    try:
        if view["source"] != {"document_id": document_id, "element_id": element["element_id"]}:
            raise ValueError
        context = view["context"]
        if context["whitespace_mode"] not in {"prose", "preserve"}:
            raise ValueError
        if context["whitespace_mode"] == "prose":
            _context(context["basis"], prose=True)
        replacement = _make_view(element, document_id, context)
        validate_mapping(replacement, element)
        if replacement["output"]["cleaned_text"] == view["output"]["cleaned_text"]:
            return replacement
    except (KeyError, TypeError, AttributeError, ValueError):
        pass
    output = candidate.get("output")
    if not isinstance(output, dict):
        output = {}
        candidate["output"] = output
    output.update(mapping_status="unavailable", segments=[],
                  mapping_note="보존 원문에서 같은 정제 문자열과 매핑을 재확인할 수 없습니다.")
    return candidate


def _source_fragments(element, start, end):
    fragments, known = [], []
    cursor = 0
    try:
        for index, span in enumerate(element["source_spans"]):
            bounds = span["text_range"]
            a, b = bounds["start"], bounds["end"]
            if not (type(a) is int and type(b) is int and
                    a == cursor and a < b <= len(element["text"])):
                raise ValueError
            cursor = b
            left, right = max(start, a), min(end, b)
            if left < right:
                position = span["position"]
                fragments.append({"span_index": index, "text_range": _range(left, right),
                                  "position": deepcopy(position),
                                  "extraction_method": span["extraction_method"]})
                known.append(any(position.get(key) is not None for key in (
                    "page", "section", "paragraph_index", "table_index", "cell", "region")))
        if cursor != len(element["text"]):
            raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError):
        return [], "unavailable"
    location = ("unavailable" if not any(known) else "partial" if not all(known)
                else "single" if len(fragments) == 1 else "multiple")
    return fragments, location


def _unavailable(status):
    return {"status": status, "mapping_precision": "unavailable", "raw_range": None,
            "evidence_quote": None, "source_fragments": [], "location_status": "unavailable",
            "review_required": True, "review_reasons": ["other"],
            "review_note": "정제 범위를 원문에 연결할 수 없습니다.", "mapping_rebuilt": False}


def recover_source(cleaned: dict, *, document_id: str, element_id: str,
                   cleaned_range: dict[str, int]) -> dict:
    """같은 실행의 정제 범위를 최소 연속 원문과 원래 위치로 복원한다.

    손상된 매핑은 보존 원문에서 재생성하되 정제 문자열이 같을 때만 사용한다.
    다른 문자열의 이전 오프셋이나 문자열 첫 일치를 근거로 사용하지 않는다.
    """
    if not isinstance(document_id, str) or not document_id or cleaned.get("document_id") != document_id:
        return _unavailable("source_mismatch")
    elements = [e for e in cleaned["document"]["elements"] if e["element_id"] == element_id]
    views = [v for v in cleaned["views"] if v.get("source") == {
        "document_id": document_id, "element_id": element_id}]
    if len(elements) != 1 or len(views) != 1:
        return _unavailable("source_mismatch")
    element, view = elements[0], views[0]
    rebuilt = False
    try:
        validate_mapping(view, element)
    except ValueError:
        view = repair_mapping(view, element, document_id=document_id)
        if view["output"]["mapping_status"] != "complete":
            return _unavailable("mapping_unavailable")
        rebuilt = True
    output = view["output"]
    if not isinstance(cleaned_range, dict):
        return _unavailable("invalid_selection")
    start, end = cleaned_range.get("start"), cleaned_range.get("end")
    if not (type(start) is int and type(end) is int and
            0 <= start < end <= len(output["cleaned_text"])):
        return _unavailable("invalid_selection")
    selected = []
    precision = "exact"
    for segment in output["segments"]:
        source, target = segment["source_range"], segment["cleaned_range"]
        if segment["operation"] == "delete":
            if start < target["start"] < end:
                selected.append((source["start"], source["end"]))
            continue
        left, right = max(start, target["start"]), min(end, target["end"])
        if left >= right:
            continue
        if segment["operation"] == "copy":
            selected.append((source["start"] + left - target["start"],
                             source["start"] + right - target["start"]))
        else:
            selected.append((source["start"], source["end"]))
            if (left, right) != (target["start"], target["end"]):
                precision = "expanded"
    raw_start, raw_end = selected[0][0], selected[-1][1]
    fragments, location = _source_fragments(element, raw_start, raw_end)
    reasons = []
    notes = []
    if precision == "expanded":
        reasons.append("normalization_uncertain")
        notes.append("변환 단위 일부 선택을 원문 전체 단위로 확장했으므로 값의 근거를 재검토해야 합니다.")
    if location in {"partial", "unavailable"}:
        reasons.append("other")
        notes.append("원문 위치가 일부 또는 전부 미확보입니다.")
    return {"status": "mapped", "mapping_precision": precision,
            "raw_range": _range(raw_start, raw_end),
            "evidence_quote": element["text"][raw_start:raw_end],
            "source_fragments": fragments, "location_status": location,
            "review_required": bool(reasons), "review_reasons": reasons,
            "review_note": " ".join(notes) or None, "mapping_rebuilt": rebuilt}
