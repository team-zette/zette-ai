"""분석 구현 버전의 코드·fixture·계약 예시 일치 검증."""

from __future__ import annotations

import json
from pathlib import Path

from ai.versions import ANALYSIS_VERSION
from evaluation.pipeline_runner import DEFAULT_VERSIONS
from evaluation.scripts.build_pipeline_comparison_examples import build_fixture


ROOT = Path(__file__).resolve().parents[1]


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_analysis_version_is_centralized_for_runtime_and_generated_fixture():
    source = _load(ROOT / "evaluation/examples/extraction_prompt_examples.json")
    generated = build_fixture(source["examples"][0], source)

    assert ANALYSIS_VERSION == "0.2.0-dev.1"
    assert DEFAULT_VERSIONS["analysis_version"] == ANALYSIS_VERSION
    assert generated["versions"]["analysis_version"] == ANALYSIS_VERSION


def test_persisted_fixtures_and_contract_examples_use_current_analysis_version():
    comparison = _load(
        ROOT / "evaluation/examples/pipeline_comparison_examples.json"
    )
    examples = [ROOT / "docs/examples/analysis_success.json"]
    examples.extend(sorted((ROOT / "docs/examples/failures").glob("*.json")))

    assert {
        fixture["versions"]["analysis_version"]
        for fixture in comparison["fixtures"]
    } == {ANALYSIS_VERSION}
    assert {
        _load(path)["execution_metadata"]["analysis_version"]
        for path in examples
    } == {ANALYSIS_VERSION}
