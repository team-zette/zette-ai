
import json
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from ai.extraction_normalizer import FIELDS, normalize_extraction
from scripts.build_contract_bundle import (
    build_bundle,
    check_internal_refs,
)


ROOT = Path(__file__).resolve().parents[1]

LEGACY_DIR = ROOT / "docs" / "schemas" / "legacy"

ORIGINAL_PATH = (
    LEGACY_DIR / "analysis_success-0.1.1.schema.json"
)

BUNDLE_PATH = (
    LEGACY_DIR / "analysis_success-0.1.1.bundle.schema.json"
)

ANSWER_PATH = (
    ROOT / "evaluation" / "schemas" / "answer_key.schema.json"
)


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def validators():
    original = load_json(ORIGINAL_PATH)
    answer = load_json(ANSWER_PATH)
    bundle = load_json(BUNDLE_PATH)

    registry = Registry().with_resource(
        answer["$id"],
        Resource.from_contents(answer),
    )

    original_validator = Draft202012Validator(
        original,
        registry=registry,
        format_checker=FormatChecker(),
    )

    bundle_validator = Draft202012Validator(
        bundle,
        registry=Registry(),
        format_checker=FormatChecker(),
    )

    return original_validator, bundle_validator


@pytest.fixture
def success_response():
    example = load_json(
        ROOT / "docs" / "examples" / "analysis_success.json"
    )

    location = {
        "locator_type": "pdf_text",
        "page": 1,
        "section": None,
        "paragraph_index": 0,
        "table_index": None,
        "cell": None,
        "image_region": None,
        "locator_text": None,
        "location_note": "합성 테스트 원문",
    }

    document = {
        "document_complete": True,
        "paragraphs": [
            {
                "text": "신청자는 19세 이상이어야 합니다.",
                "source_location": location,
            }
        ],
        "date_candidates": [],
        "coverage": {
            "status": "complete",
            "issues": [],
            "warning_links": [],
        },
    }

    intermediate = {
        "fields": {
            field: [] for field in FIELDS
        }
    }

    intermediate["fields"]["eligibility_conditions"] = [
        {
            "item_status": "present",
            "paragraph_index": 0,
            "source_value": "19세 이상",
            "evidence_quote": "신청자는 19세 이상이어야 합니다.",
            "normalized_value": {
                "subject": "신청자",
                "attribute": "연령",
                "comparator": "at_least",
                "value": "19",
                "unit": "세",
                "condition": None,
                "exceptions": [],
            },
            "review_reasons": [],
            "review_note": None,
        }
    ]

    fields = normalize_extraction(
        intermediate,
        document,
    )["fields"]

    original = load_json(ORIGINAL_PATH)

    file_keys = original["$defs"]["file_metadata"]["required"]

    execution_keys = original["$defs"][
        "execution_metadata"
    ]["required"]

    return {
        "contract_schema_version": "0.1.1",
        "result_schema_version": "1.0.0",
        "status": "success",
        "request_context": deepcopy(
            example["request_context"]
        ),
        "file": {
            key: deepcopy(example["file"][key])
            for key in file_keys
        },
        "analysis_result": {
            "fields": fields,
        },
        "execution_metadata": {
            key: deepcopy(
                example["execution_metadata"][key]
            )
            for key in execution_keys
        },
    }


def assert_same_validation(validators, data, expected):
    original, bundle = validators

    assert original.is_valid(data) is expected
    assert bundle.is_valid(data) is expected


# 1. 통합 스키마 재생성 결과 일치
def test_bundle_is_up_to_date(monkeypatch, tmp_path):
    import scripts.build_contract_bundle as builder

    generated = tmp_path / "generated.schema.json"

    monkeypatch.setattr(
        builder,
        "OUTPUT_PATH",
        generated,
    )

    build_bundle()

    assert load_json(generated) == load_json(BUNDLE_PATH)


# 2. 독립적인 내부 참조 검증
def test_bundle_has_only_internal_refs():
    bundle = load_json(BUNDLE_PATH)

    Draft202012Validator.check_schema(bundle)

    check_internal_refs(bundle, bundle)


# 3. 정상 성공 응답
def test_valid_success(validators, success_response):
    assert_same_validation(
        validators,
        success_response,
        True,
    )


# 4. 필수 항목 누락
def test_missing_required_property(
    validators,
    success_response,
):
    success_response.pop("request_context")

    assert_same_validation(
        validators,
        success_response,
        False,
    )


# 5. 잘못된 계약 버전
def test_wrong_contract_version(
    validators,
    success_response,
):
    success_response["contract_schema_version"] = "0.2.0"

    assert_same_validation(
        validators,
        success_response,
        False,
    )


# 6. 잘못된 결과 스키마 버전
def test_wrong_result_version(
    validators,
    success_response,
):
    success_response["result_schema_version"] = "1.1.0"

    assert_same_validation(
        validators,
        success_response,
        False,
    )


# 7. 잘못된 날짜 형식
def test_invalid_datetime(
    validators,
    success_response,
):
    success_response["execution_metadata"][
        "started_at"
    ] = "invalid-date"

    assert_same_validation(
        validators,
        success_response,
        False,
    )


# 8. 허용되지 않는 comparator
def test_invalid_comparator(
    validators,
    success_response,
):
    item = success_response["analysis_result"][
        "fields"
    ]["eligibility_conditions"][0]

    item["normalized_value"]["comparator"] = "invalid"

    assert_same_validation(
        validators,
        success_response,
        False,
    )


# 9. 추출 필드 누락
def test_missing_extraction_field(
    validators,
    success_response,
):
    success_response["analysis_result"][
        "fields"
    ].pop("required_documents")

    assert_same_validation(
        validators,
        success_response,
        False,
    )


# 10. 정상적인 정보 미기재 처리
def test_not_found_is_valid(
    validators,
    success_response,
):
    fields = success_response["analysis_result"]["fields"]

    item = fields["required_documents"][0]

    assert item["item_status"] == "not_found"
    assert item["normalized_value"] is None
    assert item["review_required"] is False

    assert_same_validation(
        validators,
        success_response,
        True,
    )


# 11. 정의되지 않은 추가 필드 거부
def test_additional_property(
    validators,
    success_response,
):
    success_response["unexpected_field"] = True

    assert_same_validation(
        validators,
        success_response,
        False,
    )
