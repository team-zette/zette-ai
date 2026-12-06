from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator


class AnalysisMetadata(BaseModel):
    analysis_job_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    requested_at: datetime | None = None
    result_schema_version: Literal["1.0.0"] = "1.0.0"
    language: str = "ko"
    timezone: str = "Asia/Seoul"
    deadline_at: datetime

    @field_validator("analysis_job_id", "attempt_id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("ID는 비어 있을 수 없습니다.")
        return value

    @field_validator("deadline_at", "requested_at")
    @classmethod
    def validate_datetime(cls, value):
        if value is not None and value.utcoffset() is None:
            raise ValueError("시간대 정보가 필요합니다.")
        return value

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("유효하지 않은 시간대입니다.")
        return value