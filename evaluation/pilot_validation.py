"""동결된 실제 V1과 최소 기대 라벨로 모델 재호출 없이 V2를 재생한다."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import time
import json
from typing import Any

from ai.extraction_validator import validate_grounding, validate_cross_field_consistency
from ai.gemini_extractor import validate_extraction_result
from evaluation.execution import ROOT, write_private_report
from evaluation.validation_baseline import load_v1_baseline_bundle, sha256_file
from evaluation.validation_effect import prepare_actual_validation_effect_inputs, evaluate_validation_effect
from extraction.input_adapter import ExtractionInputAdapterResult, restore_extraction_sources
from extraction.merge_policy import DateCandidatePolicy


def validation_outcome(document_id: str, source_sha256: str, response: dict | None,
                       keys: set[tuple[str, str]], *, failed: bool = False) -> dict:
    """선택한 기대 라벨 범위만 기존 효과 지표의 관측 계약으로 변환한다."""
    items = []
    if not failed and response is not None:
        for field, values in response['fields'].items():
            for item in values:
                if (field, item['item_id']) not in keys:
                    continue
                value = item.get('normalized_value') or {}
                date = value.get('due_date') or value
                review = bool(item['review_required'])
                items.append({'field_name': field, 'item_id': item['item_id'],
                    'validation_decision': 'review' if review else 'accept',
                    'review_required': review, 'date_conflict': date.get('date_type') == 'conflict',
                    'value_state': item['item_status']})
    return {'document_id': document_id, 'source_sha256': source_sha256,
            'status': 'failure' if failed else 'success', 'items': items}


def replay_validation(frozen_labels: Path, output: Path) -> dict[str, Any]:
    """라벨 동결 검증을 V2보다 먼저 수행하며 원시 V1은 수정하지 않는다."""
    baseline_root = ROOT / 'evaluation/validation_baselines'
    labels = prepare_actual_validation_effect_inputs(frozen_labels, baseline_root)
    v1, v2, traces = [], [], []
    for label in labels:
        doc = label['document']; doc_id = doc['document_id']
        manifest_path = baseline_root / doc_id / 'manifest.json'
        manifest = load_v1_baseline_bundle(manifest_path)
        def artifact(name: str) -> Any:
            return json.loads((manifest_path.parent / manifest['artifacts'][name]['path']).read_text())
        before = artifact('pre_validation_merged_result')
        source = artifact('source_restoration_trace')
        keys = {(i['field_name'], i['item_id']) for i in label['items']}
        initial = validation_outcome(doc_id, doc['source_sha256'], before, keys)
        if {(i['field_name'], i['item_id']) for i in initial['items']} != keys:
            raise ValueError('기대 라벨 항목이 동결 V1에 없습니다.')
        started = time.perf_counter()
        after = deepcopy(before)
        failure = None
        try:
            validate_extraction_result(after)
            validate_grounding(after, deepcopy(source['document_input']),
                               date_candidate_policy=DateCandidatePolicy.REVIEW_FIRST)
            validate_cross_field_consistency(after)
            adapted = ExtractionInputAdapterResult(status='ready',
                document_input=source['document_input'], trace=source['adapter_trace'],
                failure=None, _recovery_context=source.get('recovery_context'))
            after = restore_extraction_sources(after, adapted)
            validate_extraction_result(after)
            validate_cross_field_consistency(after)
        except Exception as exc:
            # 상세 원문/오류 메시지는 출력하지 않는다. 문서 거부는 손실 분모에 남는다.
            failure = type(exc).__name__
        v1.append(initial)
        v2.append(validation_outcome(doc_id, doc['source_sha256'], after, keys,
                                     failed=failure is not None))
        traces.append({'document_id': doc_id, 'v1_manifest_sha256': sha256_file(manifest_path),
                       'elapsed_sec': time.perf_counter() - started, 'failure_type': failure,
                       'before': before, 'after': None if failure else after})
    metrics = evaluate_validation_effect(evaluation_origin='actual', labels=None,
        v1_outcomes=v1, v2_outcomes=v2, frozen_label_manifest=frozen_labels,
        baseline_root=baseline_root)
    report = {'artifact_kind': 'limited_pilot_validation_effect', 'model_calls': 0,
              'metrics': metrics, 'v1_outcomes': v1, 'v2_outcomes': v2, 'traces': traces}
    write_private_report(report, output)
    return report
