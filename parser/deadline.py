"""문서 파싱 단계에서 공유하는 deadline 예산 계산.

외부 OCR 호출을 시작하기 전에 남은 시간에서 호출자가 전달한 반환 여유를
제외한다. 여유 시간의 값과 취소 전파 정책은 이 모듈에서 결정하지 않는다.
"""

from __future__ import annotations

from datetime import datetime, timezone

from parser.errors import ParserTimeoutError


def parse_deadline(deadline_at: str | datetime | None) -> datetime | None:
    """시간대가 있는 deadline 문자열 또는 datetime을 표준 datetime으로 변환한다."""
    if deadline_at is None:
        return None

    if isinstance(deadline_at, str):
        try:
            parsed = datetime.fromisoformat(deadline_at)
        except ValueError as exc:
            raise ValueError("deadline_at 형식이 올바르지 않습니다.") from exc
    elif isinstance(deadline_at, datetime):
        parsed = deadline_at
    else:
        raise ValueError("deadline_at은 문자열 또는 datetime이어야 합니다.")

    if parsed.tzinfo is None:
        raise ValueError("deadline_at에는 시간대 정보가 필요합니다.")
    return parsed


def remaining_seconds(
    deadline: datetime | None,
    *,
    return_margin_sec: float = 0.0,
) -> float | None:
    """새 작업에 쓸 수 있는 잔여 시간을 반환하거나 deadline 만료를 알린다."""
    if isinstance(return_margin_sec, bool) or not isinstance(
        return_margin_sec, (int, float)
    ) or return_margin_sec < 0:
        raise ValueError("return_margin_sec은 0 이상의 숫자여야 합니다.")
    if deadline is None:
        return None

    usable = (deadline - datetime.now(timezone.utc)).total_seconds() - return_margin_sec
    if usable <= 0:
        raise ParserTimeoutError(
            "마감시각까지 남은 시간이 부족하여 다음 문서 처리 단계를 시작하지 않았습니다."
        )
    return usable
