"""비용 승인 결속과 CLI의 네트워크 없는 배치 회귀."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import pytest
from evaluation import pilot_cli as cli
from evaluation.execution import digest, file_digest


def approval_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, 'code_fingerprint', lambda: 'code')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text('{}')
    pricing = {'model_id': 'test-model', 'source_url': 'https://example.test/pricing',
               'as_of': '2026-12-11', 'usd_per_million_tokens': {
                   'input_tokens': .3, 'output_tokens': 2.5, 'thinking_tokens': 2.5}}
    approval = {'status': 'approved', 'approval_reference': 'test-only explicit approval',
                'manifest_sha256': file_digest(manifest), 'pricing_sha256': digest(pricing),
                'code_sha256': 'code', 'model_id': 'test-model', 'document_ids': ['S04'],
                'scope': 'pilot', 'max_calls': 3, 'cost_limit_usd': .3,
                'input_budget': 32768, 'max_output_tokens': 16384, 'operational': False}
    return manifest, pricing, approval


@pytest.mark.parametrize('key,value', [('status','pending'), ('manifest_sha256','changed'),
    ('pricing_sha256','changed'), ('code_sha256','changed'), ('model_id','different'),
    ('document_ids',['S04','S04']), ('max_calls',4), ('cost_limit_usd',0),
    ('input_budget',0), ('max_output_tokens',True), ('max_token_count_requests',201), ('operational',1),
    ('cost_limit_usd',float('nan')), ('cost_limit_usd',float('inf'))])
def test_unapproved_or_changed_execution_never_passes(tmp_path, monkeypatch, key, value):
    manifest, pricing, approval = approval_fixture(tmp_path, monkeypatch)
    approval[key] = value
    with pytest.raises(ValueError):
        cli.validate_approval(approval, manifest, pricing)


def test_valid_approval_and_missing_v1_do_not_invent_results(tmp_path, monkeypatch):
    manifest, pricing, approval = approval_fixture(tmp_path, monkeypatch)
    cli.validate_approval(approval, manifest, pricing)
    assert cli.capture_v1({'pre_validation_runs': []}) is None


def test_batch_orchestration_preserves_failures_and_writes_private_reports(tmp_path, monkeypatch):
    from evaluation import pilot_dataset, execution
    monkeypatch.setattr(cli, 'ROOT', tmp_path)
    monkeypatch.setattr(execution, 'ROOT', tmp_path)
    manifest, pricing, approval = approval_fixture(tmp_path, monkeypatch)
    root = tmp_path / 'evaluation/validation_reports'
    root.mkdir(parents=True)
    label = tmp_path / 'evaluation/labels/ground_truth/S04_answer.json'
    label.parent.mkdir(parents=True)
    fields = {f: [] for f in ('eligibility_conditions','periods','final_deadlines','required_documents',
               'application_methods','required_actions')}
    label.write_text(json.dumps({'schema_version':'1.1.0','fields':fields}))
    manifest = root / 'manifest.json'
    manifest.write_text(json.dumps({'dataset_version':'test', 'documents':[{
        'document_id':'S04','source_file':'evaluation/documents/originals/test.png',
        'source_sha256':'a'*64,'label_file':str(label.relative_to(tmp_path)), 'scopes':{},
        'excluded_items':{}}]}))
    approval['manifest_sha256'] = file_digest(manifest)
    ap, pp = root/'approval.json', root/'pricing.json'
    ap.write_text(json.dumps(approval)); pp.write_text(json.dumps(pricing))
    monkeypatch.setattr(pilot_dataset, 'require_pilot_document', lambda *_: {})
    monkeypatch.setattr(cli, 'runtime_environment', lambda: {'api_key_present':True,
        'packages':{'google-genai':'test'},'tesseract':'test','code_sha256':'code'})
    monkeypatch.setattr(cli, 'GeminiTokenMeter', lambda *_, **__: len)
    monkeypatch.setattr(cli, 'load_system_prompt', lambda: 'test')
    def execute(**kwargs):
        assert kwargs['pilot_manifest_path'] == manifest
        return {'document_id':'S04', 'model_id':'test-model', 'phase':'quality',
            'execution_origin':'MOCK_PROVIDER','performance_evaluation':False,
            'api_calls':0,'attempts':[], 'usage_contract_status':'valid',
            'status':'failure', 'pre_validation_runs':[], 'versions':{'result_schema_version':'1.1.0'},
            'runs':[{'mode':'RULE_ONLY','status':'failure'},
                    {'mode':'GEMINI_ONLY','status':'success','response':{'fields':fields}},
                    {'mode':'HYBRID','status':'failure'}]}
    monkeypatch.setattr(cli, 'execute_evaluation', execute)
    result = cli.run_batch(manifest, ap, pp, root/'run')
    assert result['calls'] == 0
    assert result['scores']['GEMINI_ONLY'][0]['response_schema_valid'] is True
    assert (root/'run/S04_quality.json').is_file()
    assert (root/'run/summary.json').is_file()
    assert (root/'run/summary.md').is_file()
    with pytest.raises(FileExistsError):
        cli.run_batch(manifest, ap, pp, root/'run')


def test_v1_capture_keeps_output_limit_and_restoration_context(monkeypatch, tmp_path):
    recorded = {}
    monkeypatch.setattr(cli, 'ROOT', tmp_path)
    monkeypatch.setattr(cli, 'load_system_prompt', lambda: 'fixed test prompt')
    def write(root, **kwargs):
        recorded.update(kwargs)
        return root / 'S04/manifest.json'
    monkeypatch.setattr(cli, 'write_v1_baseline_bundle', write)
    report = {'document_id':'S04', 'source_sha256':'a'*64, 'model_id':'test-model',
        'generation_settings':{'temperature':0}, 'max_output_tokens':16384,
        'versions':{'prompt_version':'v1','preprocessing_version':'test','rule_version':'test',
                    'analysis_version':'test'}, 'raw_response':'{}','rule_candidates':[],
        'source_restoration_context':{'document':{'test':'original'}},
        'pre_validation_runs':[{'mode':'HYBRID','response':{'test':'before validation'},
            'adapter_trace':{},'document_input':{'paragraphs':[]},'merge_trace':{}}]}
    assert cli.capture_v1(report).name == 'manifest.json'
    assert recorded['capture']['execution_settings']['max_output_tokens'] == 16384
    assert recorded['artifacts']['source_restoration_trace']['recovery_context'] == report['source_restoration_context']
    assert recorded['artifacts']['pre_validation_merged_result'] == {'test':'before validation'}


def test_cost_bounds_keep_unknown_metadata_and_do_not_invent_invoice():
    pricing = {'usd_per_million_tokens':{'input_tokens':.3,'cached_input_tokens':.03,
                                        'output_tokens':2.5,'thinking_tokens':2.5}}
    report = {'api_calls':1, 'attempts':[{'usage':{'input_tokens':1000,'total_tokens':1200,
        'cached_input_tokens':None,'thinking_tokens':None,'output_tokens':200}}]}
    before = deepcopy(report)
    bounds = cli.observed_cost_bounds(report, pricing)
    assert bounds['upper_usd'] == pytest.approx(.0008)
    assert bounds['lower_usd'] == pytest.approx(.00053)
    assert bounds['actual_invoice'] is False and report == before
    assert cli.observed_cost_bounds({'api_calls':1,'attempts':[]},pricing)['upper_usd'] is None


def resumable_batch_fixture(tmp_path, monkeypatch):
    from evaluation import pilot_dataset, execution
    monkeypatch.setattr(cli, 'ROOT', tmp_path)
    monkeypatch.setattr(execution, 'ROOT', tmp_path)
    monkeypatch.setattr(cli.time, 'sleep', lambda *_: None)
    _, pricing, approval = approval_fixture(tmp_path, monkeypatch)
    root = tmp_path / 'evaluation/validation_reports'; root.mkdir(parents=True)
    fields = {f: [] for f in ('eligibility_conditions','periods','final_deadlines','required_documents',
               'application_methods','required_actions')}
    label = tmp_path / 'evaluation/labels/ground_truth/S04_answer.json'
    label.parent.mkdir(parents=True); label.write_text(json.dumps({'schema_version':'1.1.0','fields':fields}))
    rows = [{'document_id':doc,'source_file':'evaluation/documents/originals/test.png',
        'source_sha256':'a'*64,'label_file':str(label.relative_to(tmp_path)), 'scopes':{},
        'excluded_items':{}} for doc in ('S04','S02')]
    manifest = root/'manifest.json'; manifest.write_text(json.dumps({'dataset_version':'test','documents':rows}))
    approval.update(document_ids=['S04','S02'],manifest_sha256=file_digest(manifest))
    ap, pp = root/'approval.json', root/'pricing.json'
    ap.write_text(json.dumps(approval)); pp.write_text(json.dumps(pricing))
    monkeypatch.setattr(pilot_dataset, 'require_pilot_document', lambda *_: {})
    monkeypatch.setattr(cli, 'runtime_environment', lambda: {'api_key_present':True,
        'packages':{'google-genai':'test'},'tesseract':'test','code_sha256':'code'})
    class Meter:
        def __init__(self,*_,on_request=None,**__): self.calls=0; self.on_request=on_request
        @property
        def request_count(self): return self.calls
    monkeypatch.setattr(cli,'GeminiTokenMeter',Meter)
    monkeypatch.setattr(cli,'load_system_prompt',lambda:'test')
    return manifest,ap,pp,root/'run',fields


def mock_job(document, fields, **extras):
    return {'document_id':document.document_id,'model_id':'test-model','phase':'quality',
            'source_sha256':'a'*64,'api_calls':0,'attempts':[], 'usage_contract_status':'valid',
            'status':'success','pre_validation_runs':[], 'versions':{'result_schema_version':'1.1.0'},
            'runs':[{'mode':mode,'status':'success','response':{'fields':fields}}
                    for mode in ('RULE_ONLY','GEMINI_ONLY','HYBRID')],**extras}


def test_quota_checkpoint_stops_later_jobs_and_explicit_resume_preserves_reservations(tmp_path, monkeypatch):
    manifest,ap,pp,output,fields = resumable_batch_fixture(tmp_path,monkeypatch)
    calls=[]
    def execute(**kwargs):
        calls.append(kwargs['document'].document_id)
        meter=kwargs['config'].input_config.measure
        meter.calls+=1; meter.on_request(meter)
        kwargs['budget'].reserve(.01)
        if len(calls)==1:
            return mock_job(kwargs['document'],fields,status='failure',quota_exhausted=True,
                error_code='FREE_QUOTA_EXHAUSTED',api_calls=1,attempts=[{'usage':None}])
        return mock_job(kwargs['document'],fields,api_calls=1,attempts=[{'usage':None}])
    monkeypatch.setattr(cli,'execute_evaluation',execute)
    result=cli.run_batch(manifest,ap,pp,output)
    assert result['status']=='paused_free_quota' and calls==['S04']
    assert result['calls']==result['token_count_requests']==1
    assert not (output/'S02_quality.json').exists()
    assert not (output/'S04_quality.json').exists()
    assert len(list(output.glob('quota_*.json')))==1
    checkpoint=json.loads((output/'checkpoint.json').read_text())
    assert checkpoint['reserved_cost_usd']==pytest.approx(.01)
    result=cli.run_batch(manifest,ap,pp,output,resume=True)
    assert calls==['S04','S04','S02']
    assert result['status']=='completed' and result['calls']==3
    assert result['token_count_requests']==3 and result['reserved_cost_usd']==pytest.approx(.03)
    cli.run_batch(manifest,ap,pp,output,resume=True)
    assert calls==['S04','S04','S02']


def test_resume_skips_completed_job_and_approved_call_cap_leaves_later_job_pending(tmp_path, monkeypatch):
    manifest,ap,pp,output,fields = resumable_batch_fixture(tmp_path,monkeypatch)
    approval=json.loads(ap.read_text()); approval['max_calls']=1; ap.write_text(json.dumps(approval))
    calls=[]
    def execute(**kwargs):
        calls.append(kwargs['document'].document_id); kwargs['budget'].reserve(.01)
        return mock_job(kwargs['document'],fields,api_calls=1,attempts=[{'usage':None}])
    monkeypatch.setattr(cli,'execute_evaluation',execute)
    result=cli.run_batch(manifest,ap,pp,output)
    assert result['status']=='paused_approved_cap' and calls==['S04']
    assert 'S04_quality' in result['completed_jobs'] and 'S02_quality' not in result['completed_jobs']
    result=cli.run_batch(manifest,ap,pp,output,resume=True)
    assert result['status']=='paused_approved_cap' and calls==['S04']
    approval['cost_limit_usd']=.5; ap.write_text(json.dumps(approval))
    with pytest.raises(ValueError,match='재개'):
        cli.run_batch(manifest,ap,pp,output,resume=True)


def test_free_project_requires_actual_key_hash_and_no_paid_tier(tmp_path, monkeypatch):
    import hashlib
    monkeypatch.setattr(cli,'ROOT',tmp_path)
    root=tmp_path/'evaluation/validation_reports'; root.mkdir(parents=True)
    monkeypatch.setenv('GEMINI_API_KEY','synthetic-test-key')
    path=root/'free.json'
    record={'ui_tier':'free','project_id':'synthetic-project','model_id':'test-model',
            'local_key_sha256':hashlib.sha256(b'synthetic-test-key').hexdigest(),
            'local_key_matches_ui_suffix':True,'paid_tier_authorized':False}
    path.write_text(json.dumps(record))
    approval={'scope':'full','model_id':'test-model','free_only':True,
        'free_project_verification':{'path':str(path.relative_to(tmp_path)),'sha256':file_digest(path)}}
    assert cli._require_free_project(approval)['ui_tier']=='free'
    monkeypatch.setenv('GEMINI_API_KEY','different-key')
    with pytest.raises(ValueError,match='무료 프로젝트'):
        cli._require_free_project(approval)
    with pytest.raises(ValueError,match='명시적 무료'):
        cli._require_free_project({'scope':'full'})


def test_resume_recovers_report_written_before_checkpoint_without_duplicate_call(tmp_path, monkeypatch):
    manifest,ap,pp,output,fields = resumable_batch_fixture(tmp_path,monkeypatch)
    calls=[]
    def execute(**kwargs):
        calls.append(kwargs['document'].document_id); kwargs['budget'].reserve(.01)
        return mock_job(kwargs['document'],fields,api_calls=1,attempts=[{'usage':None}],
                        versions={'result_schema_version':'1.1.0','code_revision':'code'})
    monkeypatch.setattr(cli,'execute_evaluation',execute)
    original=cli._write_checkpoint
    def crash_after_report(path,state):
        if state['completed_jobs']:
            raise RuntimeError('synthetic crash after report write')
        original(path,state)
    monkeypatch.setattr(cli,'_write_checkpoint',crash_after_report)
    with pytest.raises(RuntimeError): cli.run_batch(manifest,ap,pp,output)
    assert (output/'S04_quality.json').is_file()
    monkeypatch.setattr(cli,'_write_checkpoint',original)
    result=cli.run_batch(manifest,ap,pp,output,resume=True)
    assert result['status']=='completed' and calls==['S04','S02']
    assert result['calls']==2
    assert result['completed_jobs']['S04_quality']['origin']=='recovered_after_report_write'


def test_concurrent_batch_lock_fails_before_execute(tmp_path, monkeypatch):
    import fcntl
    manifest,ap,pp,output,fields = resumable_batch_fixture(tmp_path,monkeypatch)
    def forbidden(**_): raise AssertionError('concurrent call must never reach SDK')
    monkeypatch.setattr(cli,'execute_evaluation',forbidden)
    with output.with_name(output.name+'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with pytest.raises(ValueError,match='이미 실행'):
            cli.run_batch(manifest,ap,pp,output)


def test_windows_lock_backend_uses_msvcrt_without_importing_fcntl(tmp_path, monkeypatch):
    calls = []
    fake_msvcrt = SimpleNamespace(
        LK_NBLCK=1,
        LK_UNLCK=2,
        locking=lambda fd, mode, size: calls.append((fd, mode, size)),
    )
    monkeypatch.setitem(sys.modules, 'msvcrt', fake_msvcrt)
    monkeypatch.setattr(cli.os, 'name', 'nt')

    with cli._exclusive_lock(tmp_path / 'batch.lock'):
        assert calls and calls[0][1:] == (fake_msvcrt.LK_NBLCK, 1)

    assert calls[-1][1:] == (fake_msvcrt.LK_UNLCK, 1)


def test_reused_quality_requires_complete_unchanged_input_contract(tmp_path, monkeypatch):
    from evaluation.execution import EvaluationDocument
    monkeypatch.setattr(cli,'ROOT',tmp_path)
    monkeypatch.setattr(cli,'load_system_prompt',lambda:'fixed')
    root=tmp_path/'evaluation/validation_reports'; root.mkdir(parents=True)
    path=root/'previous.json'
    model_input={'document_complete':True,'paragraphs':[],
                 'coverage':{'status':'complete'}}
    report={'document_id':'S02','source_sha256':'a'*64,'model_id':'test-model',
        'phase':'quality','status':'success','performance_evaluation':True,
        'prompt_sha256':digest('fixed'),'max_output_tokens':16384,
        'versions':{'result_schema_version':'1.1.0'},'preprocessing_mode':'ON',
        'model_input':model_input,'model_input_sha256':digest(model_input),
        'input_budget':32768,'model_request_measured_size':9000,
        'input_config':{'template':None,'annotations':None,'contexts':None},
        'adapter_trace':{'incompleteness_reasons':[]},
        'runs':[{'mode':m,'status':'success'} for m in ('RULE_ONLY','GEMINI_ONLY','HYBRID')]}
    path.write_text(json.dumps(report))
    approval={'model_id':'test-model','max_output_tokens':16384,'input_budget':65536,
        'reuse_quality_reports':{'S02':{'path':str(path.relative_to(tmp_path)),'sha256':file_digest(path)}}}
    doc=EvaluationDocument('S02',tmp_path/'source','a'*64)
    assert cli._quality_reuse(doc,approval)[0]['input_budget']==32768
    report['model_input']['document_complete']=False; path.write_text(json.dumps(report))
    approval['reuse_quality_reports']['S02']['sha256']=file_digest(path)
    with pytest.raises(ValueError,match='재사용할 수 없습니다'):
        cli._quality_reuse(doc,approval)
