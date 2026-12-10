"""결과 계약 버전별 고정 봉투 스키마 로더.

현재 계약과 배포 중인 레거시 계약은 서로 독립된 스키마 파일을 사용한다.
레거시 스키마는 현재 스키마에서 재구성하지 않아, 이후 계약 확장이 과거
소비자의 검증 규칙을 바꾸지 않게 한다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
CURRENT_CONTRACT_SCHEMA_VERSION = "0.2.0"
CURRENT_RESULT_SCHEMA_VERSION = "1.1.0"
LEGACY_CONTRACT_SCHEMA_VERSION = "0.1.1"
LEGACY_RESULT_SCHEMA_VERSION = "1.0.0"

DEPLOYED_CONTRACT_SCHEMA_VERSION = "0.1.2"
DEPLOYED_RESULT_SCHEMA_VERSION = "1.0.0"


class ContractSchemaError(ValueError):
    """지원하지 않는 계약 조합 또는 스키마 파일 오류."""



def envelope_schema_path(
    contract_schema_version: str,
    result_schema_version: str,
    status: str,
) -> Path:
    """버전과 결과 상태에 대응하는 불변 봉투 스키마 경로를 반환한다."""

    if status not in {"success", "failure"}:
        raise ContractSchemaError(
            "결과 상태는 success 또는 failure여야 합니다."
        )

    if (
        contract_schema_version == CURRENT_CONTRACT_SCHEMA_VERSION
        and result_schema_version == CURRENT_RESULT_SCHEMA_VERSION
    ):
        return ROOT / "docs" / "schemas" / f"analysis_{status}.schema.json"

    if (
        contract_schema_version == LEGACY_CONTRACT_SCHEMA_VERSION
        and result_schema_version == LEGACY_RESULT_SCHEMA_VERSION
    ):
        return (
            ROOT / "docs" / "schemas" / "legacy"
            / f"analysis_{status}-0.1.1.schema.json"
        )

    if (
        contract_schema_version == DEPLOYED_CONTRACT_SCHEMA_VERSION
        and result_schema_version == DEPLOYED_RESULT_SCHEMA_VERSION
    ):
        return (
            ROOT / "docs" / "schemas" / "legacy"
            / f"analysis_{status}-0.1.2.schema.json"
        )

    raise ContractSchemaError(
        "지원하지 않는 결과 계약 버전 조합입니다."
    )



def load_envelope_schema(
    contract_schema_version: str,
    result_schema_version: str,
    status: str,
) -> dict[str, Any]:
    """버전별 봉투 스키마를 JSON 객체로 읽는다."""
    path = envelope_schema_path(contract_schema_version, result_schema_version, status)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractSchemaError(f"계약 스키마를 읽을 수 없습니다: {path.name}") from exc
    if not isinstance(data, dict):
        raise ContractSchemaError(f"계약 스키마가 객체가 아닙니다: {path.name}")
    return data
