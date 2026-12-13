"""날짜 후보 추출 PoC. 업무 의미 선택이나 최종 결과 결합은 수행하지 않는다."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone


SPACE = r"[ \t]*"
SHORT_YEAR = r"['’‘][0-9]{2}"
DAY = (
    rf"(?:(?:[0-9]{{4}}|{SHORT_YEAR}){SPACE}년{SPACE}[0-9]{{1,2}}{SPACE}월{SPACE}[0-9]{{1,2}}{SPACE}일"
    rf"|[0-9]{{4}}[-./]{SPACE}[0-9]{{1,2}}[-./]{SPACE}[0-9]{{1,2}}\.?"
    rf"|[0-9]{{1,2}}{SPACE}월{SPACE}[0-9]{{1,2}}{SPACE}일"
    rf"|[0-9]{{1,2}}\.{SPACE}[0-9]{{1,2}}\.?"
    rf"|[0-9]{{4}}{SPACE}년(?:{SPACE}[0-9]{{1,2}}{SPACE}월)?|[0-9]{{1,2}}{SPACE}일)"
)
TIME = rf"(?:{SPACE}(?:오전|오후)?{SPACE}[0-9]{{1,2}}(?::[0-9]{{1,2}}(?::[0-9]{{2}}(?![0-9]))?|{SPACE}시(?!{SPACE}간)(?:{SPACE}[0-9]{{1,2}}{SPACE}분)?))"
WEEKDAY = rf"(?:{SPACE}\({SPACE}[월화수목금토일]{SPACE}\))?"
POINT = rf"{DAY}{WEEKDAY}(?:{TIME})?"
EXPRESSION = re.compile(
    rf"(?<![0-9A-Za-z./-])(?P<left>{POINT})"
    rf"(?:{SPACE}(?P<join>~|～|∼|부터|–|—|(?<=\s)-(?=\s)){SPACE}(?P<right>{POINT})?)?"
    rf"(?:{SPACE}(?P<until>까지))?(?![0-9])"
)
RELATIVE = re.compile(
    r"(?<![0-9A-Za-z가-힣])(?P<event>"
    r"[0-9]{4}년[ \t]*[0-9]{1,2}월[ \t]*[0-9]{1,2}일"
    r"|[0-9]{4}[-./][0-9]{1,2}[-./][0-9]{1,2}"
    r"|[0-9]{1,2}월[ \t]*[0-9]{1,2}일|[0-9]{1,2}일"
    r"|(?:[0-9]+차[ \t]*)?[가-힣]+(?:[ \t]+[가-힣]+){0,3}?"
    r")(?:일로부터|로부터)"
    r"[ \t]*(?P<count>[0-9]+)[ \t]*(?P<unit>영업일|일|주|개월)[ \t]*"
    r"(?P<boundary>이내|전|후)"
)
SPECIAL = re.compile(r"예산[ \t]*소진[ \t]*시까지|선착순|상시")
ZONE_NAME = (
    r"(?:UTC|GMT|KST|EST|EDT|PST|PDT|CST|CDT|MST|MDT"
    r"|[A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)*)"
)
UNSUPPORTED_TAIL = re.compile(
    r"(?:T[0-9][0-9:Zz+\-]*|:[0-9]+(?:[+-][0-9:]+)?"
    r"|[ \t]*(?:오전|오후)?[ \t]*[0-9]+[:시][0-9]+(?:분)?"
    rf"|[ \t]*\({ZONE_NAME}\)"
    r"|[ \t]*(?:UTC|GMT|KST|EST|EDT|PST|PDT|CST|CDT|MST|MDT|Z)"
    r"(?:[+-][0-9]{2}:?[0-9]{2})?\b"
    r"|[ \t]*[A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)*\b"
    r"|[ \t]*[+-][0-9]{2}:?[0-9]{2})",
    re.IGNORECASE,
)
UNSUPPORTED_ZONE = re.compile(
    rf"[ \t]*\({ZONE_NAME}\)"
    r"|[ \t]+(?:UTC|GMT|KST|EST|EDT|PST|PDT|CST|CDT|MST|MDT)"
    r"(?:[+-][0-9]{2}:?[0-9]{2})?\b"
    r"|[ \t]+[A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)*\b",
    re.IGNORECASE,
)
IDENTIFIER_PREFIX = re.compile(
    r"(?:\b(?:version|ver|build|id|revision|rev|v)|버전|식별자|코드)"
    r"[ \t]*[:=#-]?[ \t]*$", re.IGNORECASE,
)


@dataclass
class DateCandidate:
    """start/end는 입력 문자열의 0 기반 Unicode 반열린 범위다."""

    source_text: str
    start: int
    end: int
    normalized_value: dict | None
    review_reasons: list[str]
    note: str | None

    def to_dict(self) -> dict:
        """실험 결과 기록용 직렬화. 운영 후보 API를 확정하지 않는다."""
        return asdict(self)


def _value(kind: str, start: str | None = None, end: str | None = None,
           precision: str = "unknown", zone: str | None = None) -> dict:
    return {
        "date_type": kind, "start_iso": start, "end_iso": end,
        "timezone": zone, "precision": precision, "conflict_values": [],
        "notes": None,
    }


def _point(text: str, zone: str | None, *, range_year: int | None = None,
           verified_year: int | None = None) -> tuple[str | None, str, str | None]:
    """완전 날짜 또는 동일 범위에서 연도만 생략된 종료점을 정규화한다."""
    full = re.fullmatch(
        rf"(?P<day>(?:[0-9]{{4}}|{SHORT_YEAR}){SPACE}년{SPACE}[0-9]{{1,2}}{SPACE}월{SPACE}[0-9]{{1,2}}{SPACE}일"
        rf"|[0-9]{{4}}[-./]{SPACE}[0-9]{{1,2}}[-./]{SPACE}[0-9]{{1,2}}\.?)"
        rf"{WEEKDAY}(?P<time>{TIME})?", text,
    )
    if full is not None:
        year, month, day = map(int, re.findall(r"[0-9]+", full["day"]))
        if full["day"][0] in "'’‘":
            if verified_year is None or verified_year % 100 != year:
                return None, "unknown", "축약 연도를 확정할 같은 신청 일정의 명시적 연도 근거가 부족한 날짜 표현"
            year = verified_year
    else:
        full = re.fullmatch(
            rf"(?P<day>[0-9]{{1,2}}{SPACE}월{SPACE}[0-9]{{1,2}}{SPACE}일|[0-9]{{1,2}}\.{SPACE}[0-9]{{1,2}}\.?)"
            rf"{WEEKDAY}(?P<time>{TIME})?", text,
        )
        if range_year is None or full is None:
            return None, "unknown", "연도 또는 일자가 부족한 날짜 표현"
        year = range_year
        month, day = map(int, re.findall(r"[0-9]+", full["day"]))
    try:
        day_value = date(year, month, day)
        weekday = re.search(r"\(\s*([월화수목금토일])\s*\)", text)
        if weekday and "월화수목금토일"[day_value.weekday()] != weekday[1]:
            return None, "unknown", "날짜와 요일 불일치"
        if full["time"] is None:
            return day_value.isoformat(), "date", None
        numbers = list(map(int, re.findall(r"[0-9]+", full["time"])))
        if len(numbers) == 1 and not re.search(r"시\s*$", full["time"]):
            return None, "unknown", "불완전한 시각 표현"
        hour = numbers[0]
        minute = numbers[1] if len(numbers) >= 2 else 0
        second = numbers[2] if len(numbers) == 3 else 0
        if "오전" in full["time"] or "오후" in full["time"]:
            if not 1 <= hour <= 12:
                raise ValueError("12시간제 범위 오류")
            hour = hour % 12 + (12 if "오후" in full["time"] else 0)
        value = datetime(year, month, day, hour, minute, second)
        if zone is None:
            return None, "unknown", "시각의 시간대 정책 미제공"
        value = value.replace(tzinfo=timezone(timedelta(hours=9)))
        return value.isoformat(timespec="seconds"), "minute", None
    except ValueError:
        return None, "unknown", "달력 날짜 또는 시각 범위 오류"


def extract_date_candidates(text: str, *, timezone_name: str | None = None,
                            verified_years: dict[int, int] | None = None
                            ) -> list[DateCandidate]:
    """지원 표현을 원문 순으로 반환한다. 빈 목록은 정보 부재 판정이 아니다.

    시각 정규화에는 호출자가 명시한 Asia/Seoul 정책이 필요하다. 날짜만 있는
    값에는 시간대를 붙이지 않는다. 입력은 정제 전 문단 문자열을 권장한다.
    """
    if timezone_name not in (None, "Asia/Seoul"):
        raise ValueError("PoC 시간대는 None 또는 Asia/Seoul만 지원합니다.")
    candidates: list[DateCandidate] = []
    occupied: list[tuple[int, int]] = []
    for match in RELATIVE.finditer(text):
        if match["event"][0].isdigit() and not re.match(r"[0-9]+차", match["event"]):
            value = None
            reasons = ["normalization_uncertain"]
            note = "날짜를 기준으로 한 상대기한은 PoC 미지원"
        else:
            value = _value("relative_deadline")
            value.update({
                "relative_to_event": match["event"],
                "offset_value": int(match["count"]),
                "offset_unit": {"영업일": "business_day", "일": "day",
                                "주": "week", "개월": "month"}[match["unit"]],
                "boundary": {"이내": "within", "전": "before",
                             "후": "after"}[match["boundary"]],
            })
            reasons, note = [], None
        candidates.append(DateCandidate(match[0], *match.span(), value, reasons, note))
        occupied.append(match.span())
    for match in SPECIAL.finditer(text):
        if any(match.start() < end and start < match.end() for start, end in occupied):
            continue
        kind = "ongoing" if match[0] == "상시" else "first_come_first_served"
        candidates.append(DateCandidate(match[0], *match.span(), _value(kind), [], None))
    for match in EXPRESSION.finditer(text):
        if any(match.start() < end and start < match.end() for start, end in occupied):
            continue
        if IDENTIFIER_PREFIX.search(text[:match.start()]):
            continue
        verified_year = (verified_years or {}).get(match.start())
        left, left_precision, left_error = _point(
            match["left"], timezone_name, verified_year=verified_year,
        )
        right, right_precision, right_error = (None, "unknown", None)
        if match["right"]:
            right, right_precision, right_error = _point(
                match["right"], timezone_name, range_year=int(left[:4]) if left else None,
                verified_year=verified_year,
            )
        error = left_error or right_error
        tail = text[match.end():]
        unsupported = UNSUPPORTED_TAIL.match(tail)
        candidate_end = match.end()
        if re.match(r"[ \t]*(?:경|쯤|전후|무렵)", tail) and (
            left_precision == "minute" or right_precision == "minute"
        ):
            error = "불확실한 시각 표현"
        elif unsupported:
            candidate_end += unsupported.end()
            following_zone = UNSUPPORTED_ZONE.match(text[candidate_end:])
            if following_zone:
                candidate_end += following_zone.end()
            error = "지원하지 않는 시각 또는 명시 시간대 표기"
        elif match["join"] and match["right"] is None:
            if match["join"] != "부터" or re.match(r"[ \t]*[0-9]", tail) or match["until"]:
                error = "종료 경계가 누락되거나 지원하지 않는 범위 표현"
        reasons: list[str] = []
        value: dict | None
        if error:
            if "부족" in error:
                value = _value("ambiguous")
                reasons = ["date_incomplete"]
            else:
                value = None
                reasons = ["normalization_uncertain"]
        elif right is not None:
            # 혼합 정밀도는 달력 날짜로, 양쪽 시각은 실제 일시로 비교한다.
            reversed_range = (left > right if left_precision == right_precision
                              else left[:10] > right[:10])
            if reversed_range:
                value = None
                error = "시작이 종료보다 늦은 범위"
                reasons = ["normalization_uncertain"]
            else:
                precision = "minute" if "minute" in (left_precision, right_precision) else "date"
                value = _value("date_range", left, right, precision,
                               timezone_name if precision == "minute" else None)
                if verified_year is not None and left_precision != right_precision:
                    reasons = ["date_incomplete"]
                    error = "기간의 한쪽 경계에 시각이 명시되지 않아 원문 날짜만 유지함."
        elif match["join"] or match["until"]:
            start, end = (None, left) if match["until"] and not match["join"] else (left, None)
            value = _value("open_ended", start, end, left_precision,
                           timezone_name if left_precision == "minute" else None)
        else:
            # 마감인지 여부는 Gemini가 판단한다. 날짜 후보는 exact_date로 둔다.
            kind = "exact_datetime" if left_precision == "minute" else "exact_date"
            value = _value(kind, left, left, left_precision,
                           timezone_name if left_precision == "minute" else None)
        candidates.append(DateCandidate(text[match.start():candidate_end], match.start(),
                                        candidate_end, value, reasons, error))
    return sorted(candidates, key=lambda candidate: candidate.start)
