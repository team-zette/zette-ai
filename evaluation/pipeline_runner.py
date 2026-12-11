"""합성 A/B/C 재생과 별도 LIVE_GEMINI provider 실행 경계."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
import hashlib
import json
from pathlib import Path
from typing import Any, Callable

from ai.versions import ANALYSIS_VERSION
from ai.extraction_errors import ExtractionInputError
from ai.extraction_merger import HybridMergeResult, merge_extraction
from ai.extraction_normalizer import FIELDS
from ai.extraction_validator import (
    validate_cross_field_consistency,
    validate_document_alternatives,
    validate_document_obligations,
    validate_source_evidence,
)
from ai.gemini_extractor import validate_extraction_result
from evaluation.pipeline_comparison import (
    ExecutionOrigin,
    ExtractionMode,
    MeasurementStatus,
    validate_comparison_semantics,
)
from extraction import (
    ExtractionInputConfig,
    PreprocessingMode,
    adapt_extraction_input,
)
from preprocessing import build_common_document


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_PATH = ROOT / "evaluation" / "examples" / "extraction_prompt_examples.json"
DEFAULT_VERSIONS = {
    "analysis_version": ANALYSIS_VERSION,
    "prompt_version": "v1",
    "preprocessing_version": "0.1.0",
    "rule_version": "date-rules-v1",
    "result_schema_version": "1.0.0",
}


@dataclass(frozen=True)
class PipelineConfig:
    """기능 경로와 입력 경계를 명시하는 실행 설정."""

    mode: ExtractionMode = ExtractionMode.HYBRID
    execution_origin: ExecutionOrigin = ExecutionOrigin.FIXTURE_REPLAY
    preprocessing_mode: PreprocessingMode = PreprocessingMode.OFF
    input_budget: int | None = None
    measure: Callable[[str], int] | None = field(default=None, repr=False, compare=False)
    measurement_basis: str | None = None
    versions: dict[str, str] = field(default_factory=lambda: deepcopy(DEFAULT_VERSIONS))
    model_id: str | None = None
    deadline_at: str | datetime | None = None

    def validate(self) -> None:
        if not isinstance(self.mode, ExtractionMode):
            raise ValueError("mode는 ExtractionMode여야 합니다.")
        if not isinstance(self.execution_origin, ExecutionOrigin):
            raise ValueError("execution_origin은 ExecutionOrigin이어야 합니다.")
        if not isinstance(self.preprocessing_mode, PreprocessingMode):
            raise ValueError("preprocessing_mode은 PreprocessingMode여야 합니다.")
        if self.preprocessing_mode == PreprocessingMode.ON and (
            type(self.input_budget) is not int
            or self.input_budget <= 0
            or not callable(self.measure)
        ):
            raise ValueError("전처리 ON에는 양수 예산과 입력 계측기가 필요합니다.")
        if self.execution_origin == ExecutionOrigin.LIVE_GEMINI:
            if self.mode != ExtractionMode.HYBRID:
                raise ValueError("운영 실호출은 LIVE_GEMINI + HYBRID만 허용합니다.")
            if self.preprocessing_mode != PreprocessingMode.ON:
                raise ValueError("실호출은 운영 예산을 적용하는 전처리 ON만 허용합니다.")
            if (
                type(self.input_budget) is not int
                or self.input_budget <= 0
                or not callable(self.measure)
                or self.measurement_basis != "operational_tokens"
            ):
                raise ValueError("실호출에는 운영 토큰 예산과 계측기가 필요합니다.")
            if not isinstance(self.model_id, str) or not self.model_id.strip():
                raise ValueError("실호출에는 명시적인 Gemini 모델 ID가 필요합니다.")
            if self.deadline_at is None:
                raise ValueError("실호출에는 전체 실행 deadline이 필요합니다.")
        else:
            if self.model_id is not None or self.deadline_at is not None:
                raise ValueError("fixture 재생 설정에는 모델 ID나 실호출 deadline을 넣을 수 없습니다.")
            if (
                self.preprocessing_mode == PreprocessingMode.ON
                and self.measurement_basis != "test_unicode_codepoints"
            ):
                raise ValueError("fixture 전처리 계측은 테스트용 문자 수 기준만 허용합니다.")
            if self.preprocessing_mode == PreprocessingMode.OFF and any(
                value is not None
                for value in (self.input_budget, self.measure, self.measurement_basis)
            ):
                raise ValueError("fixture 전처리 OFF에는 예산이나 계측 설정을 넣을 수 없습니다.")

    def snapshot(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "execution_origin": self.execution_origin.value,
            "preprocessing_mode": self.preprocessing_mode.value,
            "input_budget": self.input_budget,
            "measurement_basis": self.measurement_basis,
            "versions": deepcopy(self.versions),
            "model_id": self.model_id,
            "deadline_configured": self.deadline_at is not None,
        }


@dataclass(frozen=True)
class PipelineRun:
    """한 기능 모드의 payload와 입력·설정 증거."""

    mode: ExtractionMode
    payload: dict[str, Any]
    document_complete: bool
    input_summary: dict[str, Any]
    config: dict[str, Any]

    def comparison_run(self) -> dict[str, Any]:
        return {"mode": self.mode.value, "payload": deepcopy(self.payload)}


@dataclass(frozen=True)
class LivePipelineResult:
    """백엔드 경계로 전달 가능한 live 결과 allowlist."""

    mode: ExtractionMode
    result: dict[str, Any]
    provider_metadata: dict[str, Any]
    config: dict[str, Any]


_PUBLIC_USAGE_FIELDS = (
    "elapsed_sec",
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "total_tokens",
    "estimated_cost_usd",
)


def _public_provider_metadata(
    metadata: dict[str, Any],
    *,
    model_id: str,
) -> dict[str, Any]:
    """실호출 메타데이터에서 비민감 운영 계측값만 공개한다."""
    if not isinstance(metadata, dict):
        raise RuntimeError("Gemini 공급자 메타데이터 형식이 올바르지 않습니다.")

    attempts = metadata.get("attempts")
    usage = metadata.get("usage")
    if type(attempts) is not int or attempts < 1 or not isinstance(usage, dict):
        raise RuntimeError("Gemini 공급자 메타데이터 형식이 올바르지 않습니다.")

    public_usage = {"model": model_id}
    for key in _PUBLIC_USAGE_FIELDS:
        value = usage.get(key)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float))
        ):
            raise RuntimeError("Gemini 사용량 메타데이터 형식이 올바르지 않습니다.")
        public_usage[key] = value

    return {
        "model": model_id,
        "attempts": attempts,
        "usage": public_usage,
    }


class FixtureReplayProvider:
    """공개 합성 fixture만 읽으며 외부 호출 기능을 갖지 않는 provider."""

    execution_origin = ExecutionOrigin.FIXTURE_REPLAY
    network_allowed = False

    def __init__(self, path: Path = EXAMPLES_PATH):
        self._data = json.loads(path.read_text(encoding="utf-8"))

    def load(self, example_id: str) -> dict[str, Any]:
        for example in self._data["examples"]:
            if example.get("example_id") == example_id:
                return deepcopy(example)
        raise ValueError(f"합성 fixture를 찾을 수 없습니다: {example_id}")


def _require_fixture_provider(provider: Any) -> None:
    """fixture를 읽기 전에 외부 통신 가능 provider를 거부한다."""
    if getattr(provider, "network_allowed", None) is not False:
        raise ValueError("fixture provider는 네트워크 기능을 가질 수 없습니다.")


class LiveGeminiProvider:
    """실제 Gemini 호출 전용 provider. fixture 실행에서는 생성하거나 호출하지 않는다."""

    execution_origin = ExecutionOrigin.LIVE_GEMINI
    network_allowed = True

    def run(
        self,
        document: dict[str, Any],
        config: PipelineConfig,
        system_instruction: str,
        *,
        document_id: str,
    ) -> LivePipelineResult:
        config.validate()
        if config.execution_origin != ExecutionOrigin.LIVE_GEMINI:
            raise ValueError("LiveGeminiProvider에는 LIVE_GEMINI 설정이 필요합니다.")
        adapted = _adapt_document(document, document_id, config)
        from ai.gemini_extractor import extract_information_with_metadata

        merged, provider_metadata = extract_information_with_metadata(
            adapted,
            system_instruction,
            example_id=document_id,
            deadline_at=config.deadline_at,
            hybrid=True,
            model_id=config.model_id,
        )
        if not isinstance(merged, HybridMergeResult):
            raise RuntimeError("HYBRID 실호출 결과 형식이 올바르지 않습니다.")
        return LivePipelineResult(
            mode=ExtractionMode.HYBRID,
            result=merged.result,
            provider_metadata=_public_provider_metadata(
                provider_metadata,
                model_id=config.model_id,
            ),
            config=config.snapshot(),
        )


def fixture_config(
    *,
    mode: ExtractionMode = ExtractionMode.HYBRID,
    preprocessing_mode: PreprocessingMode = PreprocessingMode.ON,
) -> PipelineConfig:
    """운영 토큰으로 오인되지 않는 합성 문자 예산 설정을 만든다."""
    if preprocessing_mode == PreprocessingMode.ON:
        return PipelineConfig(
            mode=mode,
            preprocessing_mode=preprocessing_mode,
            input_budget=100_000,
            measure=len,
            measurement_basis="test_unicode_codepoints",
        )
    return PipelineConfig(mode=mode, preprocessing_mode=preprocessing_mode)


def _common_document(case: dict[str, Any]) -> dict[str, Any]:
    parsed = {
        "status": "success",
        "file_type": "hwp",
        "result": {
            "blocks": [
                {
                    "text": paragraph["text"],
                    "location": f"Section0/paragraph_{index + 1}",
                }
                for index, paragraph in enumerate(case["input"]["paragraphs"])
            ]
        },
    }
    return build_common_document(parsed)


def _adapt_document(
    document: dict[str, Any],
    document_id: str,
    config: PipelineConfig,
):
    adapted = adapt_extraction_input(
        document,
        document_id=document_id,
        config=ExtractionInputConfig(
            preprocessing_mode=config.preprocessing_mode,
            budget=config.input_budget,
            measure=config.measure,
        ),
    )
    if adapted.status != "ready":
        raise ExtractionInputError(
            "완전한 파이프라인 입력을 구성하지 못했습니다.",
            reason="INCOMPLETE_DOCUMENT",
        )
    return adapted


def _intermediate(case: dict[str, Any]) -> dict[str, Any]:
    fields = {field_name: [] for field_name in FIELDS}
    for field_name in FIELDS:
        for item in case["expected_response"]["fields"][field_name]:
            if item["item_status"] == "not_found":
                continue
            fields[field_name].append(
                {
                    "item_status": item["item_status"],
                    "paragraph_index": item["source_location"]["paragraph_index"],
                    "source_value": item["source_value"],
                    "normalized_value": deepcopy(item["normalized_value"]),
                    "evidence_quote": item["evidence_quote"],
                    "review_reasons": deepcopy(item["review_reasons"]),
                    "review_note": item["review_note"],
                }
            )
    return {"fields": fields}


def _remap_replay_response(
    response: dict[str, Any],
    paragraphs: list[dict[str, Any]],
) -> dict[str, Any]:
    remapped = deepcopy(response)
    for items in remapped["fields"].values():
        for item in items:
            if item.get("item_status") in {"not_found", "not_applicable"}:
                continue
            index = item["source_location"]["paragraph_index"]
            item["source_location"] = deepcopy(paragraphs[index]["source_location"])
    return remapped


def _rule_payload(document_input: dict[str, Any]) -> dict[str, Any]:
    candidates = [
        {
            "candidate_id": candidate["candidate_id"],
            "source_text": candidate["source_text"],
            "source_location": deepcopy(candidate["source_location"]),
            "normalized_value": deepcopy(candidate["normalized_value"]),
        }
        for candidate in document_input["date_candidates"]
        if isinstance(candidate.get("normalized_value"), dict)
    ]
    return {
        "payload_type": "rule_candidates",
        "candidate_origin": "synthetic_replay",
        "date_candidates": candidates,
    }


def _merge_records(trace: dict[str, Any], candidate_ids: set[str]) -> list[dict[str, Any]]:
    return [
        {
            "record_id": record["record_id"],
            "field_name": record["field_name"],
            "item_id": record["item_id"],
            "rule_candidate_ids": [
                candidate_id
                for candidate_id in record["rule_candidate_ids"]
                if candidate_id in candidate_ids
            ],
            "decision_code": record["decision_code"],
        }
        for record in trace["records"]
    ]


def _input_summary(adapted) -> dict[str, Any]:
    candidates = adapted.document_input["date_candidates"]
    return {
        "selected_texts": [
            paragraph["text"] for paragraph in adapted.document_input["paragraphs"]
        ],
        "source_locations": [
            deepcopy(paragraph["source_location"])
            for paragraph in adapted.document_input["paragraphs"]
        ],
        "document_complete": adapted.document_input["document_complete"],
        "candidate_ids": [candidate["candidate_id"] for candidate in candidates],
        "candidate_count": len(candidates),
        "candidates": [
            {
                "candidate_id": candidate["candidate_id"],
                "source_text": candidate["source_text"],
                "source_location": deepcopy(candidate["source_location"]),
                "normalized_value": deepcopy(candidate["normalized_value"]),
                "input_indices": deepcopy(candidate.get("input_indices", [])),
            }
            for candidate in candidates
        ],
    }


def run_fixture_mode(
    example_id: str,
    config: PipelineConfig,
    *,
    provider: FixtureReplayProvider | None = None,
) -> PipelineRun:
    """외부 호출 없이 합성 fixture의 한 기능 모드를 실행한다."""
    config.validate()
    if config.execution_origin != ExecutionOrigin.FIXTURE_REPLAY:
        raise ValueError("fixture 실행에는 FIXTURE_REPLAY 설정이 필요합니다.")
    provider = provider or FixtureReplayProvider()
    _require_fixture_provider(provider)
    case = provider.load(example_id)
    adapted = _adapt_document(
        _common_document(case),
        f"fixture/{example_id}/{config.preprocessing_mode.value}",
        config,
    )

    if config.mode == ExtractionMode.RULE_ONLY:
        payload = _rule_payload(adapted.document_input)
    elif config.mode == ExtractionMode.GEMINI_ONLY:
        replay = _remap_replay_response(
            case["expected_response"],
            adapted.document_input["paragraphs"],
        )
        validate_extraction_result(replay)
        validate_source_evidence(replay, adapted.document_input)
        validate_document_alternatives(replay, adapted.document_input)
        validate_document_obligations(replay, adapted.document_input)
        validate_cross_field_consistency(replay)
        payload = {
            "payload_type": "gemini_evaluation",
            "response_origin": "synthetic_replay",
            "response": replay,
        }
    else:
        merged = merge_extraction(_intermediate(case), adapted.document_input)
        rule_payload = _rule_payload(adapted.document_input)
        candidate_ids = {
            candidate["candidate_id"] for candidate in rule_payload["date_candidates"]
        }
        payload = {
            "payload_type": "hybrid_result",
            "response_origin": "synthetic_replay",
            "result": merged.result,
            "merge_records": _merge_records(merged.merge_trace, candidate_ids),
        }
    return PipelineRun(
        mode=config.mode,
        payload=payload,
        document_complete=adapted.document_input["document_complete"],
        input_summary=_input_summary(adapted),
        config=config.snapshot(),
    )


def run_fixture_comparison(
    example_id: str,
    *,
    preprocessing_mode: PreprocessingMode = PreprocessingMode.ON,
    provider: FixtureReplayProvider | None = None,
) -> dict[str, Any]:
    """동일 합성 입력에서 A/B/C를 각각 실제 기능 함수로 재생한다."""
    provider = provider or FixtureReplayProvider()
    _require_fixture_provider(provider)
    case = provider.load(example_id)
    base = fixture_config(preprocessing_mode=preprocessing_mode)
    runs = [
        run_fixture_mode(
            example_id,
            replace(base, mode=mode),
            provider=provider,
        )
        for mode in ExtractionMode
    ]
    fixture = {
        "comparison_schema_version": "1.0.0",
        "fixture_id": example_id,
        "title": case["title"],
        "synthetic": True,
        "fixture_kind": "pipeline_comparison_replay",
        "execution_origin": ExecutionOrigin.FIXTURE_REPLAY.value,
        "measurement_status": MeasurementStatus.NOT_MEASURED.value,
        "input_variant": f"PREPROCESSING_{preprocessing_mode.value}",
        "versions": deepcopy(base.versions),
        "document_complete": all(run.document_complete for run in runs),
        "runs": [run.comparison_run() for run in runs],
    }
    errors = validate_comparison_semantics(fixture)
    if errors:
        raise ValueError("기능 비교 의미 검증 실패: " + "; ".join(errors))
    return fixture


def run_preprocessing_comparison(
    example_id: str,
    *,
    provider: FixtureReplayProvider | None = None,
) -> dict[str, Any]:
    """C 경로의 입력·위치·후보만 비교하며 품질·성능 결론을 만들지 않는다."""
    provider = provider or FixtureReplayProvider()
    _require_fixture_provider(provider)
    case = provider.load(example_id)
    replay_digest = hashlib.sha256(
        json.dumps(_intermediate(case), ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    runs = []
    for mode in (PreprocessingMode.OFF, PreprocessingMode.ON):
        config = fixture_config(
            mode=ExtractionMode.HYBRID,
            preprocessing_mode=mode,
        )
        run = run_fixture_mode(example_id, config, provider=provider)
        runs.append(
            {
                "input_variant": f"PREPROCESSING_{mode.value}",
                "config": run.config,
                "input_summary": run.input_summary,
            }
        )
    return {
        "comparison_kind": "preprocessing_input_boundary_replay",
        "fixture_id": example_id,
        "synthetic": True,
        "execution_origin": ExecutionOrigin.FIXTURE_REPLAY.value,
        "measurement_status": MeasurementStatus.NOT_MEASURED.value,
        "performance_evaluation": False,
        "quality_conclusion": "not_evaluated",
        "variable_under_test": "preprocessing_mode",
        "fixed": {
            "parser": "build_common_document:hwp-synthetic-adapter",
            "fixture_response_sha256": replay_digest,
            "versions": deepcopy(DEFAULT_VERSIONS),
        },
        "runs": runs,
    }


def run_evaluation_comparison(**kwargs) -> dict[str, Any]:
    """실제 평가용 동일 응답 품질 비교. 합성 fixture/운영 provider와 별도 계약이다."""
    from evaluation.execution import execute_evaluation

    if "phase" in kwargs or "mode" in kwargs:
        raise ValueError("품질 비교 진입점에서 운영 단일 모드를 지정할 수 없습니다.")
    return execute_evaluation(phase="quality", **kwargs)


def run_evaluation_operation(*, mode: str, **kwargs) -> dict[str, Any]:
    """지연·호출·비용 관측을 위해 한 모드를 입력부터 새로 실행한다."""
    from evaluation.execution import execute_evaluation

    if "phase" in kwargs:
        raise ValueError("운영 실행 종류는 이 진입점에서 고정합니다.")
    return execute_evaluation(phase="operational", mode=mode, **kwargs)
