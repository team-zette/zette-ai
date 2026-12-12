"""날짜 정규화 값의 표현 차이를 의미 비교용으로만 정리한다."""

from __future__ import annotations

from datetime import date, datetime, timezone


def canonical_iso(value: str) -> str:
    """유효한 ISO 날짜·일시의 의미 비교 표현을 반환한다.

    날짜는 날짜로, 시간대 없는 일시는 로컬 표기 그대로 유지한다. 시간대가 명시된
    일시는 UTC로 환산해 서로 다른 오프셋의 동일 시각을 같은 값으로 비교한다.
    """
    try:
        if "T" not in value and " " not in value:
            return date.fromisoformat(value).isoformat()
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.isoformat(timespec="auto")
        utc_value = parsed.astimezone(timezone.utc)
        return utc_value.isoformat(timespec="auto").replace("+00:00", "Z")
    except (TypeError, ValueError):
        return value


def iso_equal(left: object, right: object) -> bool:
    """둘 다 문자열이면 ISO 표현을 정규화해 비교하고 그 외에는 그대로 비교한다."""
    if isinstance(left, str) and isinstance(right, str):
        return canonical_iso(left) == canonical_iso(right)
    return left == right


def range_end_value(candidate: dict) -> dict:
    """이미 검증된 범위의 종료점을 마감 후보와 비교할 단일 값으로 만든다."""
    end = candidate.get("end_iso")
    if candidate.get("date_type") != "date_range" or not isinstance(end, str):
        return candidate
    has_time = "T" in end
    return {
        **candidate,
        "date_type": "exact_datetime" if has_time else "exact_date",
        "start_iso": end,
        "precision": "minute" if has_time else "date",
        "timezone": candidate.get("timezone") if has_time else None,
    }


def deadline_boundary_pair(first, second):
    """Compare a complete range with a single deadline at its endpoint.

    This helper compares date values only. Callers must independently
    verify source evidence and obligation identity before linking items.
    """
    if not isinstance(first, dict) or not isinstance(second, dict):
        return first, second

    single_types = {"exact_date", "exact_datetime", "time_unspecified"}

    if (
        first.get("date_type") == "date_range"
        and isinstance(first.get("start_iso"), str)
        and isinstance(first.get("end_iso"), str)
        and second.get("date_type") in single_types
    ):
        return range_end_value(first), second

    if (
        second.get("date_type") == "date_range"
        and isinstance(second.get("start_iso"), str)
        and isinstance(second.get("end_iso"), str)
        and first.get("date_type") in single_types
    ):
        return first, range_end_value(second)

    return first, second
