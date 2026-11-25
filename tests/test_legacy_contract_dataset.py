"""동결 1.0.0 정답 라벨의 성공 봉투 검증 경로 회귀 테스트."""

from __future__ import annotations

import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_DIR = ROOT / "docs" / "validators"
if str(VALIDATOR_DIR) not in sys.path:
    sys.path.insert(0, str(VALIDATOR_DIR))

from validate_contract_dataset import (  # noqa: E402
    build_success_fixture,
    validate_legacy_success_example,
)
from validate_contract_examples import LEGACY_ANSWER_SCHEMA_PATH, load_json  # noqa: E402


def test_legacy_label_uses_frozen_envelope_without_current_coverage_requirement():
    examples = json.loads(
        (ROOT / "evaluation" / "examples" / "extraction_prompt_examples.json").read_text()
    )
    expected = examples["examples"][0]["expected_response"]
    label = {
        "schema_version": "1.0.0",
        "document": {
            "document_id": "legacy-synthetic-001",
            "title": "동결 검증용 합성 문서",
            "local_file": "evaluation/documents/legacy-synthetic.pdf",
            "source_url": "https://example.local/legacy-synthetic.pdf",
            "acquired_date": "2026-10-31",
            "sha256": "0" * 64,
        },
        "fields": expected["fields"],
    }
    fixture = build_success_fixture(label)
    errors = validate_legacy_success_example(
        fixture,
        load_json(LEGACY_ANSWER_SCHEMA_PATH),
    )
    assert not errors
    assert "coverage" not in fixture["analysis_result"]
