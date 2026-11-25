#!/usr/bin/env python3
"""비공개 정답 12건을 성공 계약의 동기·비동기 봉투로 검증한다."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from validate_contract_examples import (
    LEGACY_ANSWER_SCHEMA_PATH,
    load_json,
    validate_execution_metadata,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
LABEL_DIR = PROJECT_ROOT / "evaluation" / "labels" / "ground_truth"
EXPECTED_DOCUMENTS = 12
FILE_TYPES = {
    ".pdf": ("pdf", "application/pdf"),
    ".docx": (
        "docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    ".hwp": ("hwp", "application/x-hwp"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".png": ("image", "image/png"),
}

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from evaluation.validators.validation_helpers import lint_answer  # noqa: E402
from ai.contract_schema_loader import load_envelope_schema  # noqa: E402


def validate_legacy_success_example(
    example: dict[str, Any],
    answer_schema: dict[str, Any],
) -> list[str]:
    """1.0.0 정답과 0.1.1 봉투의 동결 호환성을 별도로 확인한다."""
    schema = load_envelope_schema("0.1.1", "1.0.0", "success")
    answer_id = answer_schema.get("$id")
    if not isinstance(answer_id, str):
        return ["레거시 정답표 스키마에 $id가 없습니다."]
    registry = Registry().with_resource(answer_id, Resource.from_contents(answer_schema))
    validator = Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())
    errors = [
        f"{'.'.join(str(part) for part in error.absolute_path) or '$'}: {error.message}"
        for error in sorted(validator.iter_errors(example), key=lambda item: str(item.path))
    ]
    if not errors:
        fields = example.get("analysis_result", {}).get("fields")
        if isinstance(fields, dict):
            errors.extend(lint_answer({"fields": fields}))
        errors.extend(validate_execution_metadata(example["execution_metadata"]))
    return errors


def build_success_fixture(label: dict[str, Any]) -> dict[str, Any]:
    """정답표를 내용 변경 없이 성공 계약 검증용 봉투로 감싼다."""
    document = label["document"]
    document_id = document["document_id"]
    source_path = Path(document["local_file"])
    detected_file_type, detected_media_type = FILE_TYPES[source_path.suffix.lower()]
    return {
        "contract_schema_version": "0.1.1",
        "result_schema_version": label["schema_version"],
        "status": "success",
        "request_context": {
            "analysis_job_id": f"contract_validation_{document_id}",
            "attempt_id": f"contract_validation_{document_id}_01",
            "ai_execution_id": None,
        },
        "file": {
            "original_filename": source_path.name,
            "declared_media_type": detected_media_type,
            "detected_file_type": detected_file_type,
            "detected_media_type": detected_media_type,
            "sha256": document["sha256"],
        },
        "analysis_result": {
            "fields": copy.deepcopy(label["fields"]),
        },
        "execution_metadata": {
            "analysis_version": "contract-validation-adapter-0.1.0",
            "gemini_model_id": "models/contract-validation-fixture",
            "preprocessing_version": "contract-validation-adapter-0.1.0",
            "inference_call_count": 1,
            "usage_status": "complete",
            "input_tokens": 0,
            "started_at": "2026-10-31T00:00:00+09:00",
            "completed_at": "2026-10-31T00:00:00+09:00",
            "total_duration_ms": 0,
            "stage_durations": {
                "input_validation": {"status": "completed", "duration_ms": 0},
                "parsing": {"status": "completed", "duration_ms": 0},
                "ocr": {"status": "skipped", "duration_ms": 0},
                "preprocessing": {"status": "completed", "duration_ms": 0},
                "inference": {"status": "completed", "duration_ms": 0},
                "output_validation": {"status": "completed", "duration_ms": 0},
            },
        },
    }


def without_ai_execution_id(data: dict[str, Any]) -> dict[str, Any]:
    """동기·비동기 본문 비교를 위해 AI 실행 식별자만 제거한다."""
    comparable = copy.deepcopy(data)
    del comparable["request_context"]["ai_execution_id"]
    return comparable


def main() -> int:
    """실제 정답을 성공 계약으로 감싸고 두 연동 방식의 일관성을 검사한다."""
    label_paths = sorted(LABEL_DIR.glob("*_answer.json"))
    if len(label_paths) != EXPECTED_DOCUMENTS:
        print(
            "비공개 실제 정답 12건이 필요합니다. "
            f"현재 {len(label_paths)}건입니다."
        )
        return 1

    answer_schema = load_json(LEGACY_ANSWER_SCHEMA_PATH)
    errors: list[str] = []
    for label_path in label_paths:
        label = json.loads(label_path.read_text(encoding="utf-8"))
        sync_fixture = build_success_fixture(label)
        errors.extend(
            f"{label_path.name}/sync: {error}"
            for error in validate_legacy_success_example(
                sync_fixture,
                answer_schema,
            )
        )

        async_fixture = copy.deepcopy(sync_fixture)
        async_fixture["request_context"]["ai_execution_id"] = (
            f"ai_execution_{label['document']['document_id']}"
        )
        errors.extend(
            f"{label_path.name}/async: {error}"
            for error in validate_legacy_success_example(
                async_fixture,
                answer_schema,
            )
        )
        if without_ai_execution_id(sync_fixture) != without_ai_execution_id(
            async_fixture
        ):
            errors.append(
                f"{label_path.name}: 동기·비동기 성공 본문이 일치하지 않음"
            )

    if errors:
        print("실제 정답 계약 검증 실패:")
        for error in errors:
            print(f"- {error}")
        return 1

    print(f"실제 정답 성공 계약 검증 통과: {len(label_paths)}건")
    print(f"동기·비동기 성공 봉투 검증 통과: {len(label_paths) * 2}건")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
