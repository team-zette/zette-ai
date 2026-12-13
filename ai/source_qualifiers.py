"""Conservative recovery of explicit qualifiers in the verified document text."""

import re

from ai.text_utils import contains_text, resolve_evidence_quote


_ELIGIBILITY_CONTEXT = re.compile(r"(?:지원|신청|응모|참여|선발)\s*(?:자격|대상|요건)")
_QUALIFICATION = re.compile(r"(?:경우|대상|한해|한하여).*(?:지원|신청|인정|적용|기준|제외)")
_AUTHORIZATION = re.compile(r"(?:작성|서명|날인|직인|서식|양식|발급|파일로\s*제출)")
_BUNDLE_HEADER = re.compile(r"^\s*[*※•-]?\s*(?:대체|추가|제출)\s*서류\s*\((.+)\)\s*$")
_FILE_BUNDLE = re.compile(r"(?:하나|한\s*개|1\s*개)(?:의)?\s*(PDF|ZIP)\s*파일(?:로)?")
_LIST_ENTRY = re.compile(r"^\s*(\d+)[.)]\s+")
_DOCUMENT_LIST_HEADING = re.compile(r"^(?:\d+(?:\.\d+)*[.)]\s*|[*※•-]\s*)?[^:：()]{1,60}(?:서류|증빙)\s*[:：]?$")
_LIST_CONNECTOR = re.compile(r",|，|·|또는|혹은|중\s*(?:택|하나)")
_SUBMISSION_TAIL = re.compile(r"(?:제출|첨부|업로드)\s*(?:필수|가능|해야\s*함)?\s*\)[.!。]?\s*$")
_DOCUMENT_NAME = r"(?:증명서|확인서|추천서|신청서|동의서|증빙서류|서류)"
_FORM_SUBMIT = re.compile(
    r"^\s*(?:(?P<step>\d+)[.)]\s*)?(?P<alias>신청서|지원서|응모서)\s*(?:를)?\s*작성\s*후\s+"
    r"(?:(?:담당자\s+)?이메일(?:\([^()\n]+\))?\s*(?:으로|로)\s*)?제출[.!。]?\s*$"
)
_FORM_LIST_ROW = re.compile(r"^\s*[①-⑳]\s*(?P<name>.+?)\s*$")
_FORM_LIST_STEP = re.compile(r"^\s*(\d+)[.)]\s+[^\n]{1,120}(?:신청서|지원서|응모서)\s+일체\s+작성\s*$")
_INTAKE_HEADING = re.compile(r"^\s*[□■※•]?\s*(?:지원|신청|접수|응모)\s*방법\s*[:：]?\s*$")
_SIGNING_OPTIONS = re.compile(
    r"^\s*※?\s*(?P<signing>[^\n]{1,60}?(?:의\s+)?서명)\s*후\s+"
    r"[^\n]{1,100}첨부\s*(?:하거나|또는|혹은)\s*[^\n]{1,100}(?:스캔본|스캔\s*파일)[^\n]{0,50}제출[^\n]{0,30}$"
)
_FILENAME_RULE = re.compile(r'^\s*[-•]\s*제출\s*시,?\s*파일명은\s*["“][^"”\n]{1,160}["”]\s*[.!。]?\s*$')


def submission_form_context(paragraphs, index, quote):
    """Resolve an alias only within a contiguous submission list and its instructions."""
    match = _FORM_SUBMIT.fullmatch(quote or "")
    if not match or type(index) is not int or not 0 <= index < len(paragraphs):
        return None
    if resolve_evidence_quote(paragraphs, index, quote).paragraph_index != index:
        return None
    scope = paragraphs[index]["source_location"]
    previous = index - 1
    signing = None
    if previous >= 0 and _same_text_scope(scope, paragraphs[previous]["source_location"]):
        signing = _SIGNING_OPTIONS.fullmatch(paragraphs[previous]["text"].strip())
        if signing:
            previous -= 1
    forms = []
    alias = match["alias"]
    while previous >= 0 and _same_text_scope(scope, paragraphs[previous]["source_location"]):
        entry = _FORM_LIST_ROW.fullmatch(paragraphs[previous]["text"])
        if entry is None:
            break
        if entry["name"].endswith(alias) or re.search(r"(?:신청서|지원서|응모서)", entry["name"]):
            forms.append((previous, entry["name"]))
        previous -= 1
    if (len(forms) != 1 or previous < 0
            or not forms[0][1].endswith(alias)
            or not _same_text_scope(scope, paragraphs[previous]["source_location"])):
        return None
    heading = paragraphs[previous]["text"].strip()
    if not _DOCUMENT_LIST_HEADING.fullmatch(heading):
        step = _FORM_LIST_STEP.fullmatch(heading)
        if (step is None or match["step"] is None or int(step[1]) + 1 != int(match["step"])
                or previous == 0
                or not _same_text_scope(scope, paragraphs[previous - 1]["source_location"])
                or not _INTAKE_HEADING.fullmatch(paragraphs[previous - 1]["text"])):
            return None
    return alias, forms[0], signing
_INTAKE_METHOD = re.compile(
    r"^(?P<section>\d+(?:\.\d+)*[.)])\s*(?:(?:접수|신청|지원|응모)\s*(?:방법|경로))\s*[:：]\s*"
    r"(?P<site>[^:：>()\n]{2,80}?(?:홈페이지|웹사이트|포털|온라인\s*시스템))\s*에서\s*(?:신청|접수|지원|응모)\s*[.。]?$"
)
_MENU_LINE = re.compile(r"^(?P<section>\d+(?:\.\d+)+)[.)]\s+(?P<path>[^\n]{5,200})$")
_MENU_ACTION = re.compile(r"(?:신청|접수|응모|지원)$")
_UNRELATED_MENU = re.compile(
    r"다운로드|자료실|문의|발표|결과\s*조회|전용|전형|\d+\s*차\s*(?:모집|접수|신청)"
    r"|\s(?:또는|혹은)\s|[;；]"
)


def _grounded(item, paragraphs):
    index = item.get("paragraph_index")
    quote = item.get("evidence_quote")
    if type(index) is not int or not 0 <= index < len(paragraphs):
        return None
    match = resolve_evidence_quote(paragraphs, index, quote)
    return index if match.quote is not None and match.paragraph_index == index else None


def _same_text_scope(first, second):
    keys = ("locator_type", "page", "section", "table_index", "cell")
    return (
        first.get("locator_type") not in {"image_region", "pdf_ocr"}
        and any(first.get(key) is not None for key in ("page", "section"))
        and all(first.get(key) == second.get(key) for key in keys)
    )


def _add_condition(value, clause):
    old = value.get("condition")
    if isinstance(old, str) and contains_text(old, clause):
        return False
    if old is not None and not isinstance(old, str):
        return False
    value["condition"] = "\n".join(filter(None, (old, clause)))
    return True


def _flag_review(item, note):
    reasons = item.setdefault("review_reasons", [])
    if not isinstance(reasons, list):
        return False
    if "exception_complex" not in reasons:
        reasons.append("exception_complex")
        previous = item.get("review_note")
        item["review_note"] = f"{previous} {note}" if isinstance(previous, str) and previous else note
    return True


def _preserve_split_document_lists(items, paragraphs):
    note = "제출 서류 목록이 다음 줄에 이어집니다. 전체 목록과 제출 조건을 원문에서 확인해야 합니다."
    for item in list(items):
        index = _grounded(item, paragraphs)
        if index is None or index == 0 or item.get("item_status") != "present":
            continue
        paragraph, previous = paragraphs[index], paragraphs[index - 1]
        location = paragraph["source_location"]
        if not (_DOCUMENT_LIST_HEADING.fullmatch(previous["text"].strip()) and
                _same_text_scope(location, previous["source_location"])):
            continue
        head = paragraph["text"].strip()
        quote = item["evidence_quote"].strip()
        if not head.startswith("(") or not _LIST_CONNECTOR.search(head) or quote.count("(") <= quote.count(")"):
            continue
        # A complete list in the same paragraph can be cited without stitching text.
        if head.count("(") == head.count(")") and _SUBMISSION_TAIL.search(head):
            if resolve_evidence_quote(paragraphs, index, head).paragraph_index == index and _flag_review(item, note):
                item["evidence_quote"] = head
            continue
        if not (head.count("(") > head.count(")") and index + 1 < len(paragraphs)):
            continue
        following = paragraphs[index + 1]
        tail = following["text"].strip()
        continuation = re.match(rf"(?:{_DOCUMENT_NAME}|[,，·]|또는|혹은)", tail) or (
            _LIST_CONNECTOR.search(head.rstrip().split()[-1]) and re.search(_DOCUMENT_NAME, tail)
        )
        # An unbalanced list, an immediate continuation with a document noun,
        # and the matching closing delimiter are all required.
        if (not _same_text_scope(location, following["source_location"])
                or _LIST_ENTRY.match(tail) or not continuation
                or not _SUBMISSION_TAIL.search(tail)
                or (head + tail).count("(") != (head + tail).count(")")):
            continue
        match = resolve_evidence_quote(paragraphs, index + 1, tail)
        if match.paragraph_index != index + 1 or not _flag_review(item, note):
            continue
        if not any(other.get("paragraph_index") == index + 1 and
                   contains_text(other.get("evidence_quote"), tail) for other in items):
            items.append({
                "item_status": "insufficient_evidence", "paragraph_index": index + 1,
                "source_value": tail, "evidence_quote": tail, "normalized_value": None,
                "review_reasons": ["evidence_insufficient", "exception_complex"], "review_note": note,
            })


def _recover_application_route(items, paragraphs):
    if len(items) != 1:
        return
    method = items[0]
    index = _grounded(method, paragraphs)
    value = method.get("normalized_value")
    if (index is None or method.get("item_status") != "present" or not isinstance(value, dict)
            or value.get("channel") != "online" or value.get("prohibited_channels")
            or method.get("review_reasons")):
        return
    general = _INTAKE_METHOD.fullmatch(method["evidence_quote"].strip())
    if general is None or value.get("endpoint") not in (None, general["site"]):
        return
    section = general["section"][:-1]
    scope = paragraphs[index]["source_location"]
    candidates = []
    for following_index in range(index + 1, len(paragraphs)):
        following = paragraphs[following_index]
        if not _same_text_scope(scope, following["source_location"]):
            break
        line = _MENU_LINE.fullmatch(following["text"].strip())
        if line is None:
            if _LIST_ENTRY.match(following["text"]) or re.match(r"^\s*\d+(?:\.\d+)+[.)]\s+", following["text"]):
                break
            continue
        if line["section"].rsplit(".", 1)[0] != section:
            break
        path = line["path"]
        if ">" in path:
            candidates.append((following_index, path))
    if len(candidates) != 1:
        return
    path_index, path = candidates[0]
    segments = [segment.strip() for segment in path.split(">")]
    if (len(segments) < 3 or segments[0] != general["site"] or not all(segments)
            or not any(_MENU_ACTION.search(segment) for segment in segments[1:-1])
            or any(_UNRELATED_MENU.search(segment) for segment in segments[1:])):
        return
    match = resolve_evidence_quote(paragraphs, path_index, path)
    if match.paragraph_index != path_index:
        return
    value["endpoint"] = general["site"]
    items.append({
        "item_status": "present", "paragraph_index": path_index,
        "source_value": match.quote, "evidence_quote": match.quote,
        "normalized_value": {"channel": "online", "endpoint": match.quote, "actor": value.get("actor")},
        "review_reasons": [], "review_note": None,
    })


def _eligibility_qualifiers(items, paragraphs):
    note = "원문의 자격 단서가 기본 조건에 어떻게 적용되는지 확인해야 합니다."
    for item in list(items):
        index = _grounded(item, paragraphs)
        if index is None or index == 0 or index + 1 >= len(paragraphs) or item.get("item_status") != "present":
            continue
        following = paragraphs[index + 1]
        clause = following["text"].strip()
        if not (clause.startswith("(") and clause.endswith(")") and _QUALIFICATION.search(clause)):
            continue
        if not _same_text_scope(paragraphs[index]["source_location"], following["source_location"]):
            continue
        # Require an enclosing eligibility heading, not an arbitrary nearby note.
        headings = [p["text"] for p in paragraphs[max(0, index - 12):index]
                    if re.match(r"^\s*\d+[.)]\s+", p["text"])]
        if not headings or not _ELIGIBILITY_CONTEXT.search(headings[-1]):
            continue
        if any(other.get("paragraph_index") == index + 1 and
               contains_text(other.get("evidence_quote"), clause) for other in items):
            continue
        normalized = item.get("normalized_value")
        if not isinstance(normalized, dict):
            continue
        exceptions = normalized.get("exceptions")
        represented = [normalized.get("condition"), *(exceptions if isinstance(exceptions, list) else [])]
        if any(isinstance(part, str) and contains_text(part, clause[1:-1]) for part in represented):
            continue
        if resolve_evidence_quote(paragraphs, index + 1, clause).paragraph_index != index + 1:
            continue
        reasons = item.setdefault("review_reasons", [])
        if not isinstance(reasons, list):
            continue
        if "exception_complex" not in reasons:
            reasons.append("exception_complex")
            previous = item.get("review_note")
            item["review_note"] = f"{previous} {note}" if isinstance(previous, str) and previous else note
        items.append({
            "item_status": "insufficient_evidence", "paragraph_index": index + 1,
            "source_value": clause, "evidence_quote": clause, "normalized_value": None,
            "review_reasons": ["evidence_insufficient", "exception_complex"], "review_note": note,
        })


def _document_qualifiers(items, paragraphs):
    by_index = {}
    for item in items:
        index = _grounded(item, paragraphs)
        value = item.get("normalized_value")
        if index is None or item.get("item_status") != "present" or not isinstance(value, dict):
            continue
        name = value.get("name")
        quote = item["evidence_quote"]
        if not isinstance(name, str) or not name.strip() or not contains_text(quote, name):
            continue
        by_index.setdefault(index, []).append(value)
        subject, separator, clause = quote.partition(":")
        if separator and contains_text(subject, name) and _AUTHORIZATION.search(clause):
            _add_condition(value, clause.strip())

    evidence = []
    for index, paragraph in enumerate(paragraphs):
        header = _BUNDLE_HEADER.fullmatch(paragraph["text"].strip())
        file_bundle = _FILE_BUNDLE.search(header[1]) if header else None
        if not (header and file_bundle and re.search(r"모두.*제출", header[1])):
            continue
        numbers = re.search(r"(?<!\d)\d+(?:\s*[,，·]\s*\d+)+", header[1])
        if not numbers:
            continue
        expected = [int(number) for number in re.findall(r"\d+", numbers[0])]
        if expected != list(range(1, len(expected) + 1)):
            continue
        values = []
        for offset, number in enumerate(expected, 1):
            row = index + offset
            if row >= len(paragraphs):
                break
            entry = _LIST_ENTRY.match(paragraphs[row]["text"])
            if (not entry or int(entry[1]) != number or not by_index.get(row)
                    or not _same_text_scope(paragraph["source_location"], paragraphs[row]["source_location"])):
                break
            values.extend(by_index[row])
        else:
            groups = {(value.get("alternative_group_id"), value.get("alternative_bundle_id")) for value in values}
            if len(groups) != 1 or not all(next(iter(groups))) or any(
                value.get("requiredness") != "conditional" or value.get("bundle_operator") != "all_of"
                or value.get("accepted_formats") not in (None, [], [file_bundle[1]])
                for value in values
            ):
                continue
            quote = paragraph["text"].strip()
            if resolve_evidence_quote(paragraphs, index, quote).paragraph_index != index:
                continue
            for value in values:
                _add_condition(value, header[1])
                value["accepted_formats"] = [file_bundle[1]]
            evidence.append({"input_index": index, "evidence_quote": quote,
                             "source_location": paragraph["source_location"]})
    return evidence


def _submission_qualifiers(documents, actions, paragraphs):
    evidence = []
    for action in list(actions):
        index = _grounded(action, paragraphs)
        context = submission_form_context(paragraphs, index, action.get("evidence_quote"))
        if action.get("item_status") != "present" or context is None:
            continue
        _, (form_index, form_name), signing = context
        matches = [
            item["normalized_value"] for item in documents
            if item.get("item_status") == "present" and _grounded(item, paragraphs) == form_index
            and isinstance(item.get("normalized_value"), dict)
            and item["normalized_value"].get("name") == form_name
        ]
        if len(matches) != 1:
            continue
        value = matches[0]
        for note_index, pattern in ((index - 1, _SIGNING_OPTIONS), (index + 1, _FILENAME_RULE)):
            if not 0 <= note_index < len(paragraphs):
                continue
            paragraph = paragraphs[note_index]
            quote = paragraph["text"].strip()
            if (not pattern.fullmatch(quote)
                    or not _same_text_scope(paragraph["source_location"], paragraphs[index]["source_location"])
                    or resolve_evidence_quote(paragraphs, note_index, quote).paragraph_index != note_index):
                continue
            if _add_condition(value, quote):
                evidence.append({"input_index": note_index, "evidence_quote": quote,
                                 "source_location": paragraph["source_location"]})
            if note_index == index - 1 and signing and not any(
                _grounded(item, paragraphs) == note_index for item in actions
            ):
                actions.append({
                    "item_status": "present", "paragraph_index": note_index,
                    "source_value": signing["signing"], "evidence_quote": quote,
                    "normalized_value": {"action": signing["signing"], "actor": "신청자",
                                         "mandatory": True, "timing_relation": "during_application"},
                    "review_reasons": [], "review_note": None,
                })
    return evidence


def preserve_source_qualifiers(fields, paragraphs):
    if (not isinstance(paragraphs, list) or any(
        not isinstance(p, dict) or not isinstance(p.get("text"), str)
        or not isinstance(p.get("source_location"), dict) for p in paragraphs
    )):
        return []
    eligibility = fields.get("eligibility_conditions")
    documents = fields.get("required_documents")
    methods = fields.get("application_methods")
    if isinstance(eligibility, list) and all(isinstance(item, dict) for item in eligibility):
        _eligibility_qualifiers(eligibility, paragraphs)
    if isinstance(methods, list) and all(isinstance(item, dict) for item in methods):
        _recover_application_route(methods, paragraphs)
    if isinstance(documents, list) and all(isinstance(item, dict) for item in documents):
        _preserve_split_document_lists(documents, paragraphs)
        evidence = _document_qualifiers(documents, paragraphs)
        actions = fields.get("required_actions")
        if isinstance(actions, list) and all(isinstance(item, dict) for item in actions):
            evidence.extend(_submission_qualifiers(documents, actions, paragraphs))
        return evidence
    return []
