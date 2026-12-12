"""승인된 비공개 제한 파일럿의 실행·V1 보존 CLI. 운영 앱과 독립적이다."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
from importlib.metadata import version, PackageNotFoundError
import json
import math
import time
import os
from pathlib import Path
import subprocess
import hashlib
from contextlib import contextmanager
from uuid import uuid4

from ai.gemini_extractor import load_system_prompt
from evaluation.execution import (
    ROOT, CallBudget, EvaluationConfig, EvaluationDocument, GeminiEvaluationProvider,
    GeminiTokenMeter, digest, file_digest, execute_evaluation, write_private_report,
    estimate_usage_cost, _private_path,
)
from evaluation.validation_baseline import write_v1_baseline_bundle, load_v1_baseline_bundle
from extraction import ExtractionInputConfig, PreprocessingMode


@contextmanager
def _exclusive_lock(path: Path):
    """플랫폼별 비차단 배치 잠금을 획득하고 해제한다."""
    with path.open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt

            # msvcrt.locking은 현재 위치부터 잠그므로 빈 파일에도 1바이트
            # 영역을 확보한다. 잠금 파일은 기존 비공개 실행 디렉터리에 있다.
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b'\0')
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError('같은 배치가 이미 실행 중입니다.') from None
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('같은 배치가 이미 실행 중입니다.') from None
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def code_fingerprint() -> str:
    """실행에 쓰는 현재 작업 사본의 코드 해시(미커밋 변경 포함)."""
    paths = sorted(p for folder in ('ai', 'evaluation', 'extraction', 'parser', 'preprocessing')
                   for p in (ROOT / folder).rglob('*.py'))
    return digest({p.relative_to(ROOT).as_posix(): file_digest(p) for p in paths})


def runtime_environment() -> dict:
    """비밀값을 출력하지 않고 설치·키 존재와 실제 실행 버전을 확인한다."""
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env')
    packages = {}
    for name in ('google-genai', 'pytesseract', 'Pillow', 'python-docx', 'PyMuPDF', 'olefile'):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    try:
        ocr = subprocess.run(['tesseract', '--version'], capture_output=True, text=True,
                             timeout=5, check=True).stdout.splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        ocr = 'unavailable'
    return {'packages': packages, 'api_key_present': bool(os.getenv('GEMINI_API_KEY')),
            'tesseract': ocr, 'code_sha256': code_fingerprint(),
            'checked_at': datetime.now(timezone.utc).isoformat(), 'api_calls': 0}


def validate_approval(approval: dict, manifest_path: Path, pricing: dict) -> None:
    """사용자가 승인한 모델·문서·호출·금액·요금·정답 버전을 실행 전에 결속한다."""
    if approval.get('status') != 'approved' or not approval.get('approval_reference'):
        raise ValueError('사용자 호출·금액 승인 기록이 필요합니다.')
    if approval.get('manifest_sha256') != file_digest(manifest_path):
        raise ValueError('승인 이후 데이터셋 manifest가 바뀌었습니다.')
    if approval.get('pricing_sha256') != digest(pricing):
        raise ValueError('승인 이후 요금표가 바뀌었습니다.')
    if approval.get('model_id') != pricing.get('model_id'):
        raise ValueError('승인 모델과 요금 모델이 다릅니다.')
    if approval.get('code_sha256') != code_fingerprint():
        raise ValueError('승인 이후 실행 코드가 바뀌었습니다.')
    ids = approval.get('document_ids')
    if not isinstance(ids, list) or not ids or len(ids) != len(set(ids)):
        raise ValueError('중복 없는 승인 문서 목록이 필요합니다.')
    if approval.get('scope') not in ('pilot', 'full'):
        raise ValueError('승인 범위를 확인하세요.')
    if type(approval.get('input_budget')) is not int or approval['input_budget'] <= 0:
        raise ValueError('양수 입력 토큰 예산이 필요합니다.')
    if type(approval.get('max_output_tokens')) is not int or approval['max_output_tokens'] <= 0:
        raise ValueError('양수 출력 토큰 상한이 필요합니다.')
    if type(approval.get('operational')) is not bool:
        raise ValueError('운영 독립 실행 여부가 필요합니다.')
    if (type(approval.get('max_token_count_requests', 200)) is not int
            or not 1 <= approval.get('max_token_count_requests', 200) <= (3000 if approval['scope']=='full' else 200)):
        raise ValueError('토큰 계측 상한은 파일럿 200회·전체 3000회 이내여야 합니다.')
    budget = CallBudget(approval['max_calls'], scope=approval['scope'],
                        full_evaluation_authorized=approval['scope'] == 'full',
                        approved_cost_limit_usd=approval['cost_limit_usd'], pricing=pricing)
    budget.validate()
    if not isinstance(approval['cost_limit_usd'], (float, int)) or isinstance(approval['cost_limit_usd'], bool) or not math.isfinite(approval['cost_limit_usd']) or approval['cost_limit_usd'] <= 0:
        raise ValueError('양수 비용 상한 승인이 필요합니다.')


def capture_v1(report: dict) -> Path | None:
    """검증 전 HYBRID 결과와 원래 입력을 기존 V1 번들 계약으로 보존한다."""
    candidates = [r for r in report.get('pre_validation_runs', []) if r['mode'] == 'HYBRID']
    if not candidates:
        return None
    record = candidates[0]
    return write_v1_baseline_bundle(
        ROOT / 'evaluation/validation_baselines', document_id=report['document_id'],
        source_sha256=report['source_sha256'],
        capture={'model_id': report['model_id'], 'execution_settings': {**report['generation_settings'],
                    'max_output_tokens': report['max_output_tokens'], 'candidate_count': 1,
                    'automatic_continuation': False, 'automatic_function_calling': False},
                 'prompt': {'version': report['versions']['prompt_version'], 'text': load_system_prompt()},
                 'preprocessing_version': report['versions']['preprocessing_version'],
                 'rule_version': report['versions']['rule_version'],
                 'analysis_version': report['versions']['analysis_version'],
                 'contract_schema_version': '1.1.0', 'result_schema_version': '1.1.0'},
        artifacts={'raw_model_response': report['raw_response'],
                   'pre_validation_merged_result': record['response'],
                   'source_restoration_trace': {'adapter_trace': record['adapter_trace'],
                                                'document_input': record['document_input'],
                                                'recovery_context': report.get('source_restoration_context'),
                                                'coordinate_space': 'pre_restoration_model_input'},
                   'date_candidates': report['rule_candidates'], 'merge_trace': record['merge_trace']})


def _write_checkpoint(path: Path, state: dict) -> None:
    """SDK 전송 전 예약 상태를 같은 비공개 디렉터리에 원자적으로 보존한다."""
    _private_path(path, ROOT / 'evaluation/validation_reports')
    state['checkpoint_sha256'] = digest({k: v for k, v in state.items() if k != 'checkpoint_sha256'})
    temp = path.with_name(path.name + '.tmp-' + uuid4().hex)
    with temp.open('x', encoding='utf-8') as file:
        json.dump(state, file, ensure_ascii=False, indent=2, allow_nan=False)
        file.flush()
        os.fsync(file.fileno())
    temp.replace(path)


def _require_free_project(approval: dict) -> dict | None:
    """무료 프로젝트 UI 증거와 실제 로컬 키를 결속한다. 결제 설정은 변경하지 않는다."""
    if approval.get('free_only') is not True:
        if approval.get('scope') == 'full':
            raise ValueError('전체 실행은 명시적 무료 프로젝트 승인 증거가 필요합니다.')
        return None
    evidence = approval.get('free_project_verification') or {}
    path = ROOT / evidence.get('path', '')
    _private_path(path, ROOT / 'evaluation/validation_reports')
    if not path.is_file() or file_digest(path) != evidence.get('sha256'):
        raise ValueError('무료 프로젝트 확인 기록 해시가 다릅니다.')
    record = json.loads(path.read_text())
    key = os.getenv('GEMINI_API_KEY', '')
    if (record.get('ui_tier') != 'free' or not key or
            record.get('local_key_sha256') != hashlib.sha256(key.encode()).hexdigest() or
            record.get('model_id') != approval['model_id'] or
            record.get('local_key_matches_ui_suffix') is not True or
            record.get('paid_tier_authorized') is not False):
        raise ValueError('현재 키·모델의 무료 프로젝트 확인이 유효하지 않습니다.')
    return {'project_id': record['project_id'], 'ui_tier': 'free',
            'verification_sha256': evidence['sha256'], 'paid_tier_authorized': False,
            'usd_limit_meaning': 'standard_tariff_equivalent_only'}


def _quality_reuse(document: EvaluationDocument, approval: dict) -> tuple[dict, Path] | None:
    """기존 품질 응답은 승인된 동일 입력 계약·완전 범위일 때만 재사용한다."""
    descriptor = approval.get('reuse_quality_reports', {}).get(document.document_id)
    if descriptor is None:
        return None
    path = ROOT / descriptor['path']
    _private_path(path, ROOT / 'evaluation/validation_reports')
    if file_digest(path) != descriptor.get('sha256'):
        raise ValueError('재사용 품질 보고서 해시가 다릅니다.')
    report = json.loads(path.read_text())
    old_budget = report.get('input_budget')
    measured = report.get('model_request_measured_size')
    model_input = report.get('model_input', {})
    config = report.get('input_config', {})
    if (report.get('document_id') != document.document_id or
            report.get('source_sha256') != document.source_sha256 or
            report.get('model_id') != approval['model_id'] or
            report.get('phase') != 'quality' or report.get('status') != 'success' or
            report.get('performance_evaluation') is not True or
            report.get('prompt_sha256') != digest(load_system_prompt()) or
            report.get('max_output_tokens') != approval['max_output_tokens'] or
            report.get('versions', {}).get('result_schema_version') != '1.1.0' or
            report.get('preprocessing_mode') != 'ON' or
            model_input.get('document_complete') is not True or
            model_input.get('coverage', {}).get('status') != 'complete' or
            report.get('model_input_sha256') != digest(model_input) or
            report.get('adapter_trace', {}).get('incompleteness_reasons') or
            type(measured) is not int or type(old_budget) is not int or
            not 0 < measured < old_budget <= approval['input_budget'] or
            any(config.get(k) is not None for k in ('template', 'annotations', 'contexts')) or
            any(r.get('status') != 'success' for r in report.get('runs', [])) or
            {r.get('mode') for r in report.get('runs', [])} != {'RULE_ONLY', 'GEMINI_ONLY', 'HYBRID'}):
        raise ValueError('기존 품질 실행의 입력/모델/범위 계약을 재사용할 수 없습니다.')
    return report, path


def run_batch(manifest_path: Path, approval_path: Path, pricing_path: Path, output: Path,
              *, resume: bool = False) -> dict:
    """같은 배치를 두 프로세스가 동시에 전송하지 못하도록 배타 잠금을 유지한다."""
    _private_path(output, ROOT / 'evaluation/validation_reports')
    output.parent.mkdir(parents=True, exist_ok=True)
    lock_path = output.with_name(output.name + '.lock')
    _private_path(lock_path, ROOT / 'evaluation/validation_reports')
    with _exclusive_lock(lock_path):
        return _run_batch_locked(manifest_path, approval_path, pricing_path, output, resume=resume)


def _run_batch_locked(manifest_path: Path, approval_path: Path, pricing_path: Path, output: Path,
                      *, resume: bool = False) -> dict:
    """무료 한도 중단 시 예약·완료 작업을 보존하고 명시적 재개만 허용한다."""
    from evaluation.pilot_dataset import require_pilot_document
    from evaluation.pilot_scoring import (rule_candidates_response, score_known_items,
        summarize_operational, render_pilot_tables, align_prediction_scopes,
        source_image_dimensions)
    for path in (manifest_path, approval_path, pricing_path, output):
        _private_path(path, ROOT / 'evaluation')
    _private_path(output, ROOT / 'evaluation/validation_reports')
    manifest = json.loads(manifest_path.read_text())
    approval = json.loads(approval_path.read_text())
    pricing = json.loads(pricing_path.read_text())
    validate_approval(approval, manifest_path, pricing)
    environment = runtime_environment()
    if not environment['api_key_present'] or environment['packages']['google-genai'] is None:
        raise ValueError('실행 키 또는 SDK가 없습니다.')
    free_project = _require_free_project(approval)
    entries = {row['document_id']: row for row in manifest['documents']}
    if set(approval['document_ids']) - entries.keys():
        raise ValueError('동결 manifest 밖 문서는 실행할 수 없습니다.')
    documents, reuse_reports = [], {}
    for doc_id in approval['document_ids']:
        row = entries[doc_id]
        document = EvaluationDocument(document_id=doc_id, source_path=ROOT / row['source_file'],
            source_sha256=row['source_sha256'], label_path=ROOT / row['label_file'],
            review_path=ROOT / row.get('review_file', f'evaluation/labels/ground_truth/{doc_id}_review.json'),
            split='development', dataset_version=manifest['dataset_version'])
        require_pilot_document(document, manifest_path)
        documents.append(document)
        reused = _quality_reuse(document, approval)
        if reused:
            reuse_reports[doc_id] = reused
        baseline = ROOT / 'evaluation/validation_baselines' / doc_id / 'manifest.json'
        if baseline.exists():
            frozen = load_v1_baseline_bundle(baseline)
            if (frozen['document']['source_sha256'] != document.source_sha256 or
                    frozen['capture']['model_id'] != approval['model_id']):
                raise ValueError('기존 V1의 원본 또는 모델이 현재 승인과 다릅니다.')
    binding = {'approval_sha256': file_digest(approval_path),
               'dataset_manifest_sha256': file_digest(manifest_path),
               'pricing_sha256': digest(pricing), 'code_sha256': environment['code_sha256'],
               'model_id': approval['model_id']}
    checkpoint = output / 'checkpoint.json'
    if output.exists():
        if not resume:
            raise FileExistsError('기존 배치는 --resume으로만 재개합니다.')
        state = json.loads(checkpoint.read_text())
        if state.get('checkpoint_sha256') != digest({k:v for k,v in state.items() if k != 'checkpoint_sha256'}):
            raise ValueError('체크포인트 무결성 해시가 다릅니다.')
        if state.get('binding') != binding:
            raise ValueError('재개 시 승인·데이터·모델·코드가 달라졌습니다.')
        if state.get('status') == 'completed':
            if file_digest(output / 'summary.json') != state.get('summary_sha256'):
                raise ValueError('완료 요약 해시가 다릅니다.')
            return json.loads((output / 'summary.json').read_text())
    else:
        if resume:
            raise ValueError('재개할 체크포인트가 없습니다.')
        output.mkdir(parents=True)
        state = {'artifact_kind': 'evaluation_checkpoint', 'binding': binding,
                 'status': 'running', 'spent_calls': 0, 'reserved_cost_usd': 0.0,
                 'token_count_requests': 0, 'completed_jobs': {}, 'quota_attempts': [],
                 'in_flight': None, 'free_project': free_project}
    # 중단 직전 전송 여부가 불명확한 예약도 반환하지 않는다.
    state['status'] = 'running'
    budget = CallBudget(approval['max_calls'], scope=approval['scope'],
        full_evaluation_authorized=approval['scope'] == 'full',
        approved_cost_limit_usd=approval['cost_limit_usd'], pricing=pricing,
        spent_calls=state['spent_calls'], reserved_cost_usd=state['reserved_cost_usd'])
    def save_reservation(value):
        state.update(spent_calls=value.spent_calls, reserved_cost_usd=value.reserved_cost_usd)
        _write_checkpoint(checkpoint, state)
    def save_meter(value):
        state['token_count_requests'] = value.request_count
        _write_checkpoint(checkpoint, state)
    budget.on_reserve = save_reservation
    meter = GeminiTokenMeter(approval['model_id'],
        max_requests=approval.get('max_token_count_requests', 200), on_request=save_meter)
    if hasattr(meter, 'calls'):
        meter.calls = state['token_count_requests']
    config = EvaluationConfig(input_config=ExtractionInputConfig(
        preprocessing_mode=PreprocessingMode.ON, budget=approval['input_budget'], measure=meter),
        model_id=approval['model_id'], system_instruction=load_system_prompt(),
        execution_origin='actual', measurement_basis='operational_tokens',
        max_output_tokens=approval['max_output_tokens'])
    from dataclasses import replace
    config = replace(config, versions={**config.versions,
        'parser_version': digest({k: v for k, v in environment['packages'].items() if k != 'google-genai'}),
        'ocr_version': environment['tesseract'], 'code_revision': environment['code_sha256']})
    _write_checkpoint(checkpoint, state)
    reports, scores, v1_references = [], defaultdict(list), []
    paused = False
    for document in documents:
        phases = [('quality', None)]
        if approval['operational']:
            phases += [('operational', mode) for mode in ('RULE_ONLY', 'GEMINI_ONLY', 'HYBRID')]
        for phase, mode in phases:
            job = document.document_id + '_' + phase + ('_' + mode if mode else '')
            orphan = output / (job + '.json')
            if job not in state['completed_jobs'] and orphan.exists():
                _private_path(orphan, ROOT / 'evaluation/validation_reports')
                # 이전 프로세스가 보고서를 쓴 직후 종료되었으면 호출 전에 복구한다.
                prior = json.loads(orphan.read_text())
                if (state.get('in_flight') != job or prior.get('document_id') != document.document_id
                        or prior.get('source_sha256') != document.source_sha256
                        or prior.get('model_id') != approval['model_id'] or prior.get('phase') != phase
                        or prior.get('versions', {}).get('code_revision') != environment['code_sha256']):
                    raise ValueError('고아 실행 보고서를 안전하게 복구할 수 없습니다. 새 호출을 하지 않습니다.')
                state['completed_jobs'][job] = {'path': str(orphan.relative_to(ROOT)),
                    'sha256': file_digest(orphan), 'origin': 'recovered_after_report_write'}
                state['in_flight'] = None
                _write_checkpoint(checkpoint, state)
            if job in state['completed_jobs']:
                descriptor = state['completed_jobs'][job]
                path = ROOT / descriptor['path']
                _private_path(path, ROOT / 'evaluation/validation_reports')
                if file_digest(path) != descriptor['sha256']:
                    raise ValueError('완료 작업 보고서가 변경되었습니다.')
                report = json.loads(path.read_text())
            elif phase == 'quality' and document.document_id in reuse_reports:
                report, path = reuse_reports[document.document_id]
                state['completed_jobs'][job] = {'path': str(path.relative_to(ROOT)),
                    'sha256': file_digest(path), 'origin': 'approved_previous_quality'}
                _write_checkpoint(checkpoint, state)
            else:
                if (budget.spent_calls >= budget.max_calls or
                        state['token_count_requests'] >= approval.get('max_token_count_requests', 200) or
                        budget.reserved_cost_usd >= approval['cost_limit_usd']):
                    state.update(status='paused_approved_cap', in_flight=None)
                    _write_checkpoint(checkpoint, state)
                    paused = True
                    break
                # 모델 생성의 기본 분당15회 상한에 맞춘 짧은 간격. 429는 자동 재시도하지 않는다.
                if phase != 'operational' or mode != 'RULE_ONLY':
                    last = state.get('last_generation_job_started_at')
                    if last is not None:
                        wait = max(0.0, 4.1 - (time.time() - last))
                        if wait:
                            time.sleep(min(wait, 4.1))
                    state['last_generation_job_started_at'] = time.time()
                state['in_flight'] = job
                _write_checkpoint(checkpoint, state)
                report = execute_evaluation(document=document, config=config, provider=GeminiEvaluationProvider(),
                    budget=budget, phase=phase, mode=mode, pilot_manifest_path=manifest_path)
                report['cost'] = estimate_usage_cost(report, pricing)
                report['cost_bounds'] = observed_cost_bounds(report, pricing)
                if free_project:
                    report['billing_status'] = 'verified_free_tier_no_paid_authorization'
                    report['usd_amount_meaning'] = 'standard_tariff_equivalent_not_invoice'
                quota_pause = report.get('quota_exhausted') or report.get('error_code') == 'FREE_QUOTA_EXHAUSTED'
                cap_pause = (report.get('error_code') in {'CALL_BUDGET_EXCEEDED', 'CALL_OR_COST_BUDGET_EXCEEDED'}
                    or (report.get('status') != 'success' and
                        state['token_count_requests'] >= approval.get('max_token_count_requests', 200)))
                if quota_pause or cap_pause:
                    path = output / ('quota_' + job + '_' + uuid4().hex + '.json')
                    write_private_report(report, path)
                    state['quota_attempts'].append({'path': str(path.relative_to(ROOT)),
                        'sha256': file_digest(path), 'job': job})
                    state.update(status='paused_free_quota' if quota_pause else 'paused_approved_cap', in_flight=None,
                                 retry_after_sec=report.get('retry_after_sec'))
                    _write_checkpoint(checkpoint, state)
                    paused = True
                    break
                path = output / (job + '.json')
                write_private_report(report, path)
                state['completed_jobs'][job] = {'path': str(path.relative_to(ROOT)),
                    'sha256': file_digest(path), 'origin': 'current_execution'}
                state['in_flight'] = None
                _write_checkpoint(checkpoint, state)
            reports.append(report)
            if phase == 'quality':
                baseline = ROOT / 'evaluation/validation_baselines' / document.document_id / 'manifest.json'
                reused = baseline.exists()
                if not reused:
                    capture_v1(report)
                if baseline.exists():
                    frozen = load_v1_baseline_bundle(baseline)
                    raw_path = baseline.parent / frozen['artifacts']['raw_model_response']['path']
                    v1_references.append({'document_id': document.document_id,
                        'manifest_file': str(baseline.relative_to(ROOT)), 'manifest_sha256': file_digest(baseline),
                        'reused_existing': reused,
                        'matches_current_quality_response': json.loads(raw_path.read_text()) == report.get('raw_response')})
                label = json.loads(document.label_path.read_text())
                row = entries[document.document_id]
                for run in report['runs']:
                    response = run.get('response')
                    if run['mode'] == 'RULE_ONLY':
                        response = rule_candidates_response(run.get('date_candidates', []),
                            report.get('model_input', {}).get('paragraphs', []))
                    if response is not None and 'schema_version' not in response:
                        response = {'schema_version': report['versions']['result_schema_version'], **response}
                    predicted_scopes = align_prediction_scopes(
                        label, response, row.get('scopes', {}),
                        image_dimensions=source_image_dimensions(document.source_path),
                    )
                    score = score_known_items(label, response, scopes=row.get('scopes'),
                        prediction_scopes=predicted_scopes, excluded_items=row.get('excluded_items', []),
                        status=run['status'], date_eligible_ids=approval.get('date_eligible_ids', {}).get(document.document_id))
                    score['document_id'] = document.document_id
                    scores[run['mode']].append(score)
        if paused:
            break
    summary = {'artifact_kind': 'limited_pilot_measurement', **binding, 'environment': environment,
        'status': state['status'] if paused else 'completed', 'scores': dict(scores),
        'operational': summarize_operational(reports), 'v1_baselines': v1_references,
        'token_count_requests': state['token_count_requests'], 'calls': budget.spent_calls,
        'reserved_cost_usd': budget.reserved_cost_usd, 'free_project': free_project,
        'completed_jobs': state['completed_jobs'], 'quota_attempts': state['quota_attempts'],
        'reused_quality_calls': sum(r.get('api_calls', 0) for r in reports
                                    if r['document_id'] in reuse_reports and r.get('phase') == 'quality'),
        'limitations': ['13문서 개발 파일럿; 일반화 정확도가 아님',
            '미실행 작업은 한도 중단으로 대기하며 실패로 추가하지 않음',
            'USD는 표준 요금 환산액이며 검증된 무료 프로젝트의 청구액이 아님',
            '전체 Precision/F1·완전 추출률 보류; 추가 출력은 미판정',
            '품질 B/C는 응답 공유; 처리 시간 비교는 별도 운영 실행만 사용']}
    summary_path = output / ('paused_summary_' + uuid4().hex + '.json' if paused else 'summary.json')
    write_private_report(summary, summary_path)
    summary_path.with_suffix('.md').write_text(render_pilot_tables(dict(scores), summary['operational']))
    if not paused:
        state.update(status='completed', summary_sha256=file_digest(summary_path), in_flight=None)
        _write_checkpoint(checkpoint, state)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('environment', help='네트워크 호출 없이 설치·키 존재 확인')
    run = sub.add_parser('run', help='동결 manifest와 별도 사용자 비용 승인 기록 필요')
    for name in ('manifest', 'approval', 'pricing', 'output'):
        run.add_argument('--' + name, required=True, type=Path)
    run.add_argument('--resume', action='store_true', help='동일 승인·코드의 체크포인트 재개')
    validation = sub.add_parser('validation', help='동결 기대 라벨로 같은 V1의 V2 재생; 모델 호출 없음')
    validation.add_argument('--labels', required=True, type=Path)
    validation.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.command == 'environment':
        print(json.dumps(runtime_environment(), ensure_ascii=False, indent=2))
    elif args.command == 'validation':
        from evaluation.pilot_validation import replay_validation
        result = replay_validation(args.labels.resolve(), args.output.resolve())
        print(json.dumps({'model_calls': result['model_calls']}))
    else:
        result = run_batch(args.manifest.resolve(), args.approval.resolve(), args.pricing.resolve(), args.output.resolve(), resume=args.resume)
        print(json.dumps({'calls': result['calls'], 'reserved_cost_usd': result['reserved_cost_usd']}))



def observed_cost_bounds(report: dict, pricing: dict) -> dict:
    """누락 usage를 0으로 채우지 않고 관측 총토큰의 요금 구간을 계산한다."""
    rates = pricing['usd_per_million_tokens']
    low = high = 0.0
    rows = report.get('attempts', [])
    if len(rows) != report.get('api_calls'):
        return {'lower_usd': None, 'upper_usd': None, 'actual_invoice': False}
    for attempt in rows:
        usage = attempt.get('usage') or {}
        input_tokens, total_tokens = usage.get('input_tokens'), usage.get('total_tokens')
        if (type(input_tokens) is not int or type(total_tokens) is not int
                or not 0 <= input_tokens <= total_tokens):
            return {'lower_usd': None, 'upper_usd': None, 'actual_invoice': False}
        cached = usage.get('cached_input_tokens')
        billed_output = total_tokens - input_tokens
        min_input_rate = min(rates['input_tokens'], rates.get('cached_input_tokens', rates['input_tokens']))
        min_input = input_tokens * min_input_rate if cached is None else (
            (input_tokens - cached) * rates['input_tokens'] + cached * rates['cached_input_tokens'])
        max_input = input_tokens * rates['input_tokens'] if cached is None else min_input
        low += (min_input + billed_output * min(rates['output_tokens'], rates['thinking_tokens'])) / 1e6
        high += (max_input + billed_output * max(rates['output_tokens'], rates['thinking_tokens'])) / 1e6
    return {'lower_usd': low, 'upper_usd': high, 'actual_invoice': False,
            'basis': '관측 input/total 토큰과 요금 구간. 캐시·생각 누락값은 수정하지 않음'}


def summarize_saved_reports(manifest_path: Path, approval_path: Path, pricing_path: Path,
                             directory: Path, output_path: Path) -> dict:
    """저장된 실제 응답만으로 집계를 복구한다. 모델을 다시 호출하지 않는다."""
    from evaluation.pilot_scoring import (align_prediction_scopes, rule_candidates_response,
        score_known_items, source_image_dimensions, summarize_operational, render_pilot_tables)
    _private_path(directory, ROOT / 'evaluation/validation_reports')
    manifest = json.loads(manifest_path.read_text())
    approval = json.loads(approval_path.read_text())
    pricing = json.loads(pricing_path.read_text())
    if file_digest(manifest_path) != approval['manifest_sha256'] or digest(pricing) != approval['pricing_sha256']:
        raise ValueError('원래 동결/요금 승인과 다릅니다.')
    reports, scores, bounds = [], defaultdict(list), []
    entries = {r['document_id']: r for r in manifest['documents']}
    for doc_id in approval['document_ids']:
        path = directory / (doc_id + '_quality.json')
        report = json.loads(path.read_text())
        if report['source_sha256'] != entries[doc_id]['source_sha256']:
            raise ValueError('저장된 실행 원본 해시가 다릅니다.')
        reports.append(report); bounds.append(observed_cost_bounds(report, pricing))
        row = entries[doc_id]; label = json.loads((ROOT / row['label_file']).read_text())
        for run in report['runs']:
            response = run.get('response')
            if run['mode'] == 'RULE_ONLY':
                response = rule_candidates_response(run.get('date_candidates', []),
                    report.get('model_input', {}).get('paragraphs', []))
            if response is not None and 'schema_version' not in response:
                response = {'schema_version': report['versions']['result_schema_version'], **response}
            alignment = align_prediction_scopes(
                label, response, row['scopes'],
                image_dimensions=source_image_dimensions(ROOT / row['source_file']),
            ) if run['status']=='success' else {}
            score = score_known_items(label, response, scopes=row['scopes'], prediction_scopes=alignment,
                excluded_items=row['excluded_items'], status=run['status'],
                date_eligible_ids=approval.get('date_eligible_ids', {}).get(doc_id))
            score['document_id'] = doc_id; scores[run['mode']].append(score)
    summary = {'artifact_kind':'limited_pilot_recovered_measurement', 'model_calls_for_recovery':0,
        'dataset_manifest_sha256':file_digest(manifest_path), 'approval_sha256':file_digest(approval_path),
        'planned_documents':approval['document_ids'], 'scores':dict(scores),
        'operational':summarize_operational(reports), 'generation_calls':sum(r['api_calls'] for r in reports),
        'token_count_requests':sum(r.get('token_count_api_calls',0) for r in reports),
        'status_counts':dict(__import__('collections').Counter(r['status'] for r in reports)),
        'cost_bounds':bounds,'source_reports':{str(directory / (r['document_id']+'_quality.json')):
            file_digest(directory / (r['document_id']+'_quality.json')) for r in reports},
        'limitations':['S04入力上限超過は失敗として分母に残す', '공유 응답 실행의 서비스 p50/p95는 미측정',
                       '출력 범위 미판정은 N/A; 캐시·생각 토큰 미반환으로 비용 점추정 N/A']}
    summary['limitations'][0]='S04 입력 상한 초과는 실패로 분모에 유지'
    write_private_report(summary, output_path)
    output_path.with_suffix('.md').write_text(render_pilot_tables(dict(scores), summary['operational']))
    return summary


if __name__ == '__main__':
    main()
