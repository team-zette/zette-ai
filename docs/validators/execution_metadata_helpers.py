"""성공·실패 계약이 공유하는 실행시간 의미 검증."""

from __future__ import annotations

from typing import Any


def validate_stage_duration_bounds(metadata: dict[str, Any]) -> list[str]:
    """각 단계 시간이 독립 측정한 전체 실행시간을 넘는지 검사한다."""
    total_duration = metadata.get("total_duration_ms")
    stage_durations = metadata.get("stage_durations")
    if not isinstance(total_duration, int) or not isinstance(stage_durations, dict):
        return []

    errors: list[str] = []
    for stage_name, stage in stage_durations.items():
        if not isinstance(stage, dict):
            continue
        duration = stage.get("duration_ms")
        if isinstance(duration, int) and duration > total_duration:
            errors.append(
                "execution_metadata: "
                f"{stage_name} 단계 시간이 total_duration_ms보다 큼"
            )
    return errors
