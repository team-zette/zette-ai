"""문단의 모집 차수와 제출 의무를 식별해 날짜 충돌 판단에 사용한다.

normalizer(충돌 생성·검증)와 validator(최종 검증)가 반드시 같은 기준을
쓰도록 한 곳에 둔다. 기준을 바꿀 때는 이 파일만 수정한다.

같은 제출 의무의 키는 (섹션, 모집 차수, 날짜를 지운 절)이다.
- 비교 단위는 문단 전체가 아니라 날짜가 들어 있는 절이다.
  한 문단에 서로 다른 제출 의무가 있어도 구분할 수 있다.
- 섹션이 없는 문서(None)는 섹션으로 구분하지 않는다.
- 모집 차수는 절 → 문단 → 앞쪽 제목 문단 → 섹션 이름 순으로 찾는다.
"""

from __future__ import annotations

import re
from typing import Callable, Iterable

from ai.date_value_utils import canonical_iso

# '1차 모집', '2차 접수', '3차 신청'
ROUND_PATTERN = re.compile(r"(\d+)\s*차\s*(?:모집|접수|신청)")

# 같은 제출 의무인지 비교할 때 한국어 날짜와 ISO 날짜·일시 부분은 무시한다.
DATE_PATTERN = re.compile(
    r"(?:"
    r"20\d{2}년\s*\d{1,2}월\s*\d{1,2}일"
    r"(?:\s*\([월화수목금토일]\))?"
    r"(?:\s*(?:오전|오후)?\s*\d{1,2}"
    r"(?::\d{1,2}|시(?:\s*\d{1,2}\s*분)?))?"
    r"|"
    r"(?<!\d)20\d{2}-\d{1,2}-\d{1,2}"
    r"(?:[T\s]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?)?"
    r")"
)

# '본문:', '일정 안내:'처럼 같은 내용을 다른 위치에서 반복할 때 붙는 머리말
LABEL_PREFIX = re.compile(r"^(?:본문|일정\s*안내)\s*:\s*")

# 절 경계: 쉼표·세미콜론·줄바꿈, 숫자 뒤가 아닌 마침표, 대등 연결어미
CLAUSE_BOUNDARY = re.compile(
    r"[,;!?\n]|(?<!\d)\.(?=\s|$)|(?:하고|하며|이며|이고|지만|으나)(?=\s)"
)

# 제목 문단 판단: 짧고, 날짜가 없고, 문장으로 끝나지 않으며, 모집 차수가 하나뿐
HEADING_MAX_LENGTH = 40
SENTENCE_END = re.compile(r"(?:다|요)\s*[.!]?\s*$")

EXACT_DATE_TYPES = ("exact_date", "exact_datetime")

# 다른 문단의 일정을 명시적으로 가리키는 표현
# '아래 일정 항목을 따릅니다', '다음 표의 기한', '아래와 같이', '상기 일정에 따라' 등
# 앞에 한글이 붙은 경우('상위 항목', '이하 생략')는 참조로 보지 않는다.
_REFERENCE_TARGET = r"(?:의\s*)?(?:일정|표|항목|내용|기한|마감|안내|사항)"
FORWARD_REFERENCE = re.compile(
    r"(?<![가-힣])(?:아래|다음|하기)\s*" + _REFERENCE_TARGET
    + r"|(?<![가-힣])(?:아래|다음)과\s*같"
)
BACKWARD_REFERENCE = re.compile(
    r"(?<![가-힣])(?:위|상기|앞)\s*" + _REFERENCE_TARGET
    + r"|(?<![가-힣])(?:위|앞)와\s*같"
)
# 참조 표현이 가리킬 수 있는 문단 범위
REFERENCE_WINDOW = 3

ACTION_SUBMIT = re.compile(r"^(?P<target>.+?)\s*(?:을|를)?\s*제출(?:하기)?$")
GENERIC_ACTION_TARGETS = {"서류", "관련 서류", "자료", "관련 자료", "증빙", "관련 증빙"}


def _default_contains(text: str, part: str) -> bool:
    return part in text


def _paragraph(paragraphs: list, index) -> dict | None:
    if type(index) is not int or not 0 <= index < len(paragraphs):
        return None

    paragraph = paragraphs[index]
    return paragraph if isinstance(paragraph, dict) else None


def _paragraph_text(paragraphs: list, index) -> str | None:
    paragraph = _paragraph(paragraphs, index)

    if paragraph is None:
        return None

    text = paragraph.get("text")
    return text if isinstance(text, str) else None


def input_paragraph_index(
    paragraphs: list,
    location: dict | None,
    quote: str | None = None,
) -> int | None:
    """원문 위치를 모델 입력 ``paragraphs`` 배열 위치로 안전하게 역매핑한다.

    ``source_location.paragraph_index``는 원본 문단 번호이고 ``input_index``는
    모델 입력 배열 위치다. 따라서 원문 번호를 배열 첨자로 사용하지 않고,
    전체 source_location이 일치하는 문단을 찾는다. 인용문은 위치 매핑을
    보조 검증할 뿐이며 위치가 없거나 후보가 여러 개면 텍스트만으로 임의
    선택하지 않는다.
    """
    if not isinstance(location, dict):
        return None

    adapter_input = any(
        isinstance(paragraph, dict) and "input_index" in paragraph
        for paragraph in paragraphs
    )
    if not adapter_input:
        index = location.get("paragraph_index")
        if type(index) is not int or not 0 <= index < len(paragraphs):
            return None
        paragraph = paragraphs[index]
        if not isinstance(paragraph, dict):
            return None
        text = paragraph.get("text")
        if isinstance(quote, str) and (
            not isinstance(text, str) or quote not in text
        ):
            return None
        return index

    matches = [
        index
        for index, paragraph in enumerate(paragraphs)
        if isinstance(paragraph, dict)
        and paragraph.get("source_location") == location
    ]

    if isinstance(quote, str):
        matches = [
            index
            for index in matches
            if quote in (paragraphs[index].get("text") or "")
        ]

    return matches[0] if len(matches) == 1 else None

def resolve_item_paragraph_index(
    item: dict,
    paragraphs: list,
    source_trace: dict[str, int] | None = None,
) -> int | None:
    location = item.get("source_location")
    quote = item.get("evidence_quote")
    item_id = item.get("item_id")

    if not isinstance(location, dict):
        return None

    # 내부 추적 정보가 있는 경우 엄격하게 검증
    if source_trace is not None and item_id in source_trace:
        index = source_trace[item_id]

        if type(index) is not int:
            return None

        if not 0 <= index < len(paragraphs):
            return None

        paragraph = paragraphs[index]

        if not isinstance(paragraph, dict):
            return None

        if paragraph.get("source_location") != location:
            return None

        if not isinstance(quote, str) or not quote.strip():
            return None

        text = paragraph.get("text")

        if not isinstance(text, str) or quote not in text:
            return None

        return index

    # 내부 추적 정보가 없는 경우 기존 동작 유지
    return input_paragraph_index(
        paragraphs,
        location,
        quote if isinstance(quote, str) else None,
    )

def paragraph_section(paragraphs: list, index) -> str | None:
    """문단의 source_location.section. 비어 있으면 None."""
    paragraph = _paragraph(paragraphs, index)

    if paragraph is None:
        return None

    location = paragraph.get("source_location")

    if not isinstance(location, dict):
        return None

    section = location.get("section")

    if isinstance(section, str) and section.strip():
        return re.sub(r"\s+", " ", section.strip())

    return None


def clause_at(text: str, start: int, end: int) -> str:
    """text[start:end]를 포함하는 절을 반환한다."""
    clause_start = 0

    for match in CLAUSE_BOUNDARY.finditer(text):
        if match.end() <= start:
            clause_start = match.end()
        elif match.start() >= end:
            return text[clause_start:match.start()]

    return text[clause_start:]


def clause_containing(text: str, fragment: str | None) -> str:
    """fragment가 처음 등장하는 절을 반환한다. 찾지 못하면 text 전체."""
    if not fragment:
        return text

    position = text.find(fragment)

    if position == -1:
        return text

    return clause_at(text, position, position + len(fragment))


def _single_round(text: str) -> str | None:
    """텍스트에 등장하는 모집 차수가 하나뿐이면 그 번호, 아니면 None."""
    rounds = set(ROUND_PATTERN.findall(text))
    return rounds.pop() if len(rounds) == 1 else None


def is_round_heading(text: str) -> bool:
    """'1차 모집', '[2차 모집]', '1차 모집 안내' 같은 제목 문단인지 판단한다.

    '1차 모집과 2차 모집은 별도로 진행됩니다.'처럼 차수가 여러 개이거나
    문장으로 끝나는 문단은 제목이 아니다.
    """
    stripped = text.strip()

    return bool(
        stripped
        and len(stripped) <= HEADING_MAX_LENGTH
        and not DATE_PATTERN.search(stripped)
        and not SENTENCE_END.search(stripped)
        and _single_round(stripped) is not None
    )


def recruitment_round(paragraphs: list, index, clause: str | None = None) -> str | None:
    """모집 차수를 찾는다. 없으면 None.

    1. 날짜가 들어 있는 절에 차수가 하나만 있으면 그 차수
    2. 문단 전체에 차수가 하나만 있으면 그 차수
       (문단에 차수가 여러 개면 판단하지 않는다)
    3. 문단 위치에서 가장 가까운 앞쪽 제목 문단의 차수
    4. 섹션 이름에 포함된 차수
    """
    text = _paragraph_text(paragraphs, index)

    if text is None:
        return None

    if clause:
        round_id = _single_round(clause)

        if round_id:
            return round_id

    paragraph_rounds = set(ROUND_PATTERN.findall(text))

    if len(paragraph_rounds) == 1:
        return paragraph_rounds.pop()

    if len(paragraph_rounds) > 1:
        return None

    for i in range(index - 1, -1, -1):
        heading = _paragraph_text(paragraphs, i)

        if heading is not None and is_round_heading(heading):
            return _single_round(heading)

    section = paragraph_section(paragraphs, index)

    if section:
        return _single_round(section)

    return None


OUTLINE_PREFIX = re.compile(r"^\s*(?:[가-힣]|\d+(?:\.\d+)*)[.)]\s*")
_SCOPE_HEADING = re.compile(r"(?:사업|프로그램|과정|전형|모집|공고|채용|안내)$")
_NAMED_SCOPE_PREFIX = re.compile(r"^(?:사업|프로그램|전형|트랙|유형)\s+\S")
_GENERIC_HEADING = re.compile(
    r"(?:신청|지원|응모|접수|모집|선발|참여|사업|제출|운영|교육)?\s*"
    r"(?:안내|기간|일정|방법|자격|서류|절차|내용|대상|요건|유의사항|참고사항)"
)


def notice_scopes(paragraphs: list[dict], *, include_generic: bool = False) -> list[int | None]:
    """Track identifiable notice or program headings; leave unlabelled scope unknown."""
    scope = None
    scopes = []
    for index, paragraph in enumerate(paragraphs):
        text = OUTLINE_PREFIX.sub("", paragraph["text"].strip())
        title = text.strip(" []【】『』〈〉《》")
        generic = _GENERIC_HEADING.fullmatch(title)
        if (title and len(title) <= HEADING_MAX_LENGTH and not re.search(r"[:：]", title)
                and not DATE_PATTERN.search(title) and not SENTENCE_END.search(title)
                and ((include_generic and generic) or (not generic and (
                    _SCOPE_HEADING.search(title) or _NAMED_SCOPE_PREFIX.match(title)
                    or is_round_heading(title)
                )))):
            scope = index
        scopes.append(scope)
    return scopes


def obligation_key(paragraphs: list, index, date_text: str | None = None) -> tuple | None:
    """(섹션, 모집 차수, 날짜를 지운 절)을 같은 제출 의무의 식별 키로 사용한다.

    date_text를 주면 그 날짜가 들어 있는 절만 비교한다.
    """
    text = _paragraph_text(paragraphs, index)

    if text is None:
        return None

    clause = clause_containing(text, date_text)
    line = LABEL_PREFIX.sub("", clause.strip())
    line = DATE_PATTERN.sub("<DATE>", line)
    line = line.rstrip(".。")

    return (
        paragraph_section(paragraphs, index),
        recruitment_round(paragraphs, index, clause),
        re.sub(r"\s+", "", line),
    )


def item_obligation_key(
    paragraphs: list,
    item: dict,
    source_trace: dict[str, int] | None = None,
) -> tuple | None:
    """출력 항목의 안전한 입력 위치와 행동 대상을 사용해 의무 키를 만든다."""
    if not isinstance(item, dict):
        return None

    quote = item.get("evidence_quote")

    index = resolve_item_paragraph_index(
        item, paragraphs, source_trace
    )
    if index is None:
        return None

    text = _paragraph_text(paragraphs, index)
    if text is None:
        return None

    normalized = item.get("normalized_value")
    action = normalized.get("action") if isinstance(normalized, dict) else None

    if isinstance(action, str):
        action_match = ACTION_SUBMIT.fullmatch(action.strip())
        target = action_match.group("target").strip() if action_match else None
        if (
            target
            and target not in GENERIC_ACTION_TARGETS
            and text.count(target) == 1
        ):
            return obligation_key(paragraphs, index, target)

    fragments = (item.get("source_value"), quote)

    for fragment in fragments:
        if not isinstance(fragment, str) or not fragment:
            continue
        start = text.find(fragment)
        if start == -1:
            continue
        end = start + len(fragment)
        if any(
            start < boundary.start() < end
            and text[boundary.end():end].strip(" \t\r\n.。")
            for boundary in CLAUSE_BOUNDARY.finditer(text)
        ):
            continue
        return obligation_key(paragraphs, index, fragment)

    return None


def referenced_paragraphs(paragraphs: list, index) -> list[int]:
    """문단이 명시적으로 참조하는 다른 문단 번호 목록을 반환한다.

    '아래/다음/하기 ~'는 뒤쪽 REFERENCE_WINDOW개 문단을,
    '위/상기/앞 ~'은 앞쪽 REFERENCE_WINDOW개 문단을 가리킨다.
    참조 표현이 없으면 빈 목록이다.
    """
    text = _paragraph_text(paragraphs, index)

    if text is None:
        return []

    referenced = []

    if FORWARD_REFERENCE.search(text):
        referenced.extend(
            i for i in range(index + 1, min(len(paragraphs), index + 1 + REFERENCE_WINDOW))
        )

    if BACKWARD_REFERENCE.search(text):
        referenced.extend(
            i for i in range(max(0, index - REFERENCE_WINDOW), index)
        )

    return sorted(set(referenced))


def grounded_date_sources(
    paragraphs: list,
    candidates: Iterable,
    contains: Callable[[str, str], bool] = _default_contains,
    *,
    allow_open_ended: bool = False,
) -> dict[str, list[tuple[int, str]]]:
    """원문에 실제로 존재하는 날짜 후보를 ISO 값 → [(문단 번호, 후보 원문)]으로 모은다."""
    result: dict[str, list[tuple[int, str]]] = {}

    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue

        location = candidate.get("source_location")
        value = candidate.get("normalized_value")
        source_text = candidate.get("source_text")

        if not isinstance(location, dict) or not isinstance(value, dict):
            continue

        indices = candidate.get("input_indices")
        if not (
            isinstance(indices, list)
            and indices
            and all(type(index) is int for index in indices)
        ):
            index = candidate.get("input_index")
            if type(index) is not int:
                index = location.get("paragraph_index")
            indices = [index] if type(index) is int else []

        if not isinstance(source_text, str) or not source_text.strip():
            continue

        date_type = value.get("date_type")
        if date_type not in EXACT_DATE_TYPES and not (
            allow_open_ended and date_type == "open_ended"
        ):
            continue

        verify_original_location = (
            "input_indices" in candidate or type(candidate.get("input_index")) is int
        )
        for index in dict.fromkeys(indices):
            paragraph_object = _paragraph(paragraphs, index)
            paragraph = _paragraph_text(paragraphs, index)
            if (
                paragraph_object is None
                or (
                    verify_original_location
                    and paragraph_object.get("source_location") != location
                )
                or paragraph is None
                or not contains(paragraph, source_text)
            ):
                continue
            for key in ("start_iso", "end_iso"):
                iso = value.get(key)

                if isinstance(iso, str):
                    for comparable in dict.fromkeys((iso, canonical_iso(iso))):
                        sources = result.setdefault(comparable, [])

                        if (index, source_text) not in sources:
                            sources.append((index, source_text))

    return result


def classify_conflict_dates(
    paragraphs: list,
    candidates: Iterable,
    item_index,
    values: Iterable[str],
    contains: Callable[[str, str], bool] = _default_contains,
    *,
    allow_open_ended: bool = False,
) -> tuple[list[str], list[str]]:
    """충돌 날짜를 검사해 (원문 근거 없음, 다른 제출 의무) 목록을 반환한다.

    모든 날짜가 충돌 항목과 '하나의 같은' 제출 의무 키를 공유해야 한다.
    한 문단에 서로 다른 의무의 날짜가 있어도 각자 다른 키를 가지므로
    하나의 충돌로 묶이지 않는다. 두 목록이 모두 비어 있어야 유효하다.
    """
    values = list(values)
    sources = grounded_date_sources(
        paragraphs,
        candidates,
        contains,
        allow_open_ended=allow_open_ended,
    )

    lookup = {value: canonical_iso(value) for value in values}
    missing = [value for value in values if lookup[value] not in sources]
    present = [value for value in values if lookup[value] in sources]

    if not present:
        return missing, []

    def keys_of(value):
        keys = set()
        for index, text in sources[lookup[value]]:
            key = obligation_key(paragraphs, index, text)
            if key is not None:
                keys.add(key)
        return keys

    value_keys = {value: keys_of(value) for value in present}

    # 항목 문단에 있는 충돌 날짜의 절을 항목의 의무로 본다.
    item_keys = set()
    for value in present:
        for index, text in sources[lookup[value]]:
            if index == item_index:
                key = obligation_key(paragraphs, index, text)
                if key is not None:
                    item_keys.add(key)

    if not item_keys:
        fallback = obligation_key(paragraphs, item_index)
        if fallback is not None:
            item_keys.add(fallback)

    common = set.intersection(*value_keys.values()) & item_keys

    if common:
        return missing, []

    other_obligation = [
        value for value in present if not (value_keys[value] & item_keys)
    ]

    # 항목과 키가 겹치는 날짜는 있지만 모두가 공유하는 키가 없으면
    # 하나의 충돌로 볼 수 없으므로 전부 보고한다.
    return missing, other_obligation or present
