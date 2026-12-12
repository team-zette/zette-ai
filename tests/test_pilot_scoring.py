"""제한 파일럿 집계의 분모·관계 미판정·공유 실행 제외 회귀."""
from copy import deepcopy
import json
from pathlib import Path

from evaluation.pilot_scoring import (
    rule_candidates_response, score_known_items, summarize_operational, render_pilot_tables,
)
from evaluation.extraction_metrics import _valid_response


FIXTURE = Path(__file__).resolve().parents[1] / "evaluation/examples/synthetic_example.json"


def test_rule_adapter_uses_input_context_only_and_never_invents_missing_values():
    label = json.loads(FIXTURE.read_text())
    value = deepcopy(label['fields']['periods'][0]['normalized_value'])
    candidate = {'normalized_value': value, 'source_text': '2026년 11월 2일 ~ 2026년 11월 20일',
                 'source_location': label['fields']['periods'][0]['source_location'], 'input_index': 0}
    response = rule_candidates_response([candidate], [{'text': '신청 기간은 2026년 11월 2일 ~ 2026년 11월 20일까지'}])
    assert len(response['fields']['periods']) == 1
    assert response['fields']['required_documents'] == []
    assert response['fields']['final_deadlines'] == []
    assert _valid_response(response, allow_empty=True)
    candidate['normalized_value'] = {**value, 'date_type':'exact_date', 'start_iso':'2026-11-20', 'end_iso':'2026-11-20', 'precision':'date','timezone':None}
    assert len(rule_candidates_response([candidate], [{'text':'신청 마감 2026년 11월 20일까지'}])['fields']['final_deadlines']) == 1
    candidate['normalized_value'] = None
    assert not any(rule_candidates_response([candidate])['fields'].values())


def test_known_item_matching_one_to_one_and_unknown_output_is_not_false_positive():
    label = json.loads(FIXTURE.read_text())
    response = {k:deepcopy(label[k]) for k in ('schema_version','fields')}
    # Fixture contains no relation-scoped groups/dependencies.
    scopes = {i['item_id']: 'scope:' + i['item_id'] for values in label['fields'].values() for i in values}
    result = score_known_items(label,response,scopes=scopes,prediction_scopes=scopes)
    assert result['numerator'] == result['denominator'] == 10
    duplicate = deepcopy(response['fields']['eligibility_conditions'][0]); duplicate['item_id'] = 'EL-999'
    response['fields']['eligibility_conditions'].append(duplicate)
    result = score_known_items(label,response,scopes=scopes,prediction_scopes=scopes)
    assert result['numerator'] == 10
    assert result['fields']['eligibility_conditions']['unadjudicated_prediction_ids'] == ['EL-999']
    assert result['precision'] is result['f1'] is result['complete_extraction_rate'] is None
    failed = score_known_items(label,None,status='timeout')
    assert failed['denominator'] == 10 and failed['numerator'] == 0


def test_dependency_scope_missing_is_unknown_even_if_ids_match():
    label = json.loads(FIXTURE.read_text())
    label['fields']['required_actions'][0]['normalized_value']['dependency_item_ids'] = ['DOC-001']
    response = {k:deepcopy(label[k]) for k in ('schema_version','fields')}
    result = score_known_items(label,response)
    assert result['fields']['required_actions']['unknown_scope_count'] > 0
    assert result['fields']['required_actions']['value'] is None
    assert result['numerator'] < 10
    scopes = {i['item_id']: 'scope:' + i['item_id'] for values in label['fields'].values() for i in values}
    resolved = score_known_items(label,response,scopes=scopes,prediction_scopes=scopes)
    assert resolved['numerator'] == 10 and resolved['unknown_scope_count'] == 0


def test_exclusion_keeps_input_unchanged_and_failed_docs_keep_denominator():
    label = json.loads(FIXTURE.read_text()); before = deepcopy(label)
    result = score_known_items(label,None,excluded_items=['DOC-001'],status='failure')
    assert result['denominator'] == 9 and result['excluded_count'] == 1
    assert label == before


def test_operational_summary_excludes_shared_quality_and_synthetic_reports():
    base = {'phase':'operational','performance_evaluation':True,'runs':[{'mode':'HYBRID','status':'success'}],
            'elapsed_sec':10.0,'api_calls':1,'attempts':[{'usage':{'input_tokens':5,'output_tokens':2,'thinking_tokens':0,'total_tokens':7}}],
            'cost':{'estimated_cost_usd':.01}}
    timeout = {**base,'runs':[{'mode':'HYBRID','status':'timeout'}],'elapsed_sec':180.0,'attempts':[{'usage':None}], 'cost':{}}
    summary = summarize_operational([base,timeout,{**base,'phase':'quality'},{**base,'performance_evaluation':False}])
    c = summary['HYBRID']; assert c['documents'] == 2
    assert c['success'] == c['timeout'] == c['within_180_sec'] == 1
    assert c['p50_sec'] == 95.0 and c['p95_sec'] == 171.5
    assert c['tokens']['total_tokens'] is None and c['estimated_cost_usd'] is None
    text = render_pilot_tables({},summary)
    assert 'N/A' in text and '1/2' in text


def test_alternative_group_needs_all_member_scopes_and_does_not_mutate():
    label = json.loads(FIXTURE.read_text())
    docs = label['fields']['required_documents']
    # The synthetic v1.0 contract supports alternative_group_id without adding fields.
    for item in docs:
        item['normalized_value']['alternative_group_id'] = 'same-group'
    response = {k:deepcopy(label[k]) for k in ('schema_version','fields')}
    before = deepcopy(response)
    scopes = {i['item_id']: 'scope:' + i['item_id'] for values in label['fields'].values() for i in values}
    partial = {k:v for k,v in scopes.items() if k != docs[-1]['item_id']}
    report = score_known_items(label,response,scopes=scopes,prediction_scopes=partial)
    assert report['fields']['required_documents']['unknown_scope_count'] > 0
    assert response == before
    resolved = score_known_items(label,response,scopes=scopes,prediction_scopes=scopes)
    assert resolved['numerator'] == resolved['denominator'] == 10


def test_missing_usage_cannot_be_reported_as_zero_tokens_or_zero_cost():
    report = {'phase':'operational','performance_evaluation':True,
              'runs':[{'mode':'GEMINI_ONLY','status':'failure'}],
              'api_calls':1,'attempts':[],'elapsed_sec':1.0}
    summary = summarize_operational([report])['GEMINI_ONLY']
    assert summary['tokens']['total_tokens'] is None
    assert summary['estimated_cost_usd'] is None


def test_date_eligibility_subset_does_not_change_overall_matching_denominator():
    label = json.loads(FIXTURE.read_text())
    response = {k:deepcopy(label[k]) for k in ('schema_version','fields')}
    scopes = {i['item_id']: 'scope:' + i['item_id'] for values in label['fields'].values() for i in values}
    all_dates = score_known_items(label,response,scopes=scopes,prediction_scopes=scopes)
    subset = score_known_items(label,response,scopes=scopes,prediction_scopes=scopes,
                               date_eligible_ids=['DL-001'])
    assert subset['denominator'] == all_dates['denominator'] == 10
    assert subset['fields']['periods']['date_em']['denominator'] == 0
    assert subset['fields']['final_deadlines']['date_em']['numerator'] == 1
    text = render_pilot_tables({'RULE_ONLY':[subset]},summarize_operational([]))
    assert '적격 기존 기간 EM' in text and '적격 최종 마감일 EM' in text
    assert '입력/출력/생각 토큰' in text


def test_nonrelational_value_match_cannot_ignore_wrong_scope():
    label = json.loads(FIXTURE.read_text())
    response = {k:deepcopy(label[k]) for k in ('schema_version','fields')}
    scopes = {i['item_id']: 'scope:' + i['item_id'] for values in label['fields'].values() for i in values}
    wrong = {**scopes, 'EL-001':'different-context'}
    report = score_known_items(label,response,scopes=scopes,prediction_scopes=wrong)
    assert report['fields']['eligibility_conditions']['numerator'] == 0


def test_scope_alignment_uses_unique_evidence_and_location_not_normalized_value():
    from evaluation.pilot_scoring import align_prediction_scopes
    label = json.loads(FIXTURE.read_text())
    response = {k:deepcopy(label[k]) for k in ('schema_version','fields')}
    scopes = {i['item_id']: 'scope:' + i['item_id'] for values in label['fields'].values() for i in values}
    response['fields']['eligibility_conditions'][0]['item_id'] = 'EL-990'
    response['fields']['eligibility_conditions'][0]['normalized_value']['value'] = 'wrong'
    aligned = align_prediction_scopes(label,response,scopes)
    assert aligned['EL-990'] == scopes['EL-001']
    response['fields']['eligibility_conditions'][0]['source_location']['page'] = 90
    label['fields']['eligibility_conditions'][0]['source_location']['page'] = 1
    assert 'EL-990' not in align_prediction_scopes(label,response,scopes)


def test_scope_alignment_accepts_shorter_quote_and_scores_value_separately():
    from evaluation.pilot_scoring import align_prediction_scopes

    label = json.loads(FIXTURE.read_text())
    response = {k: deepcopy(label[k]) for k in ('schema_version', 'fields')}
    period = response['fields']['periods'][0]
    period['item_id'] = 'PER-990'
    period['evidence_quote'] = '2026년 11월 20일'
    scopes = {i['item_id']: 'scope:' + i['item_id']
              for values in label['fields'].values() for i in values}

    prediction_scopes = align_prediction_scopes(label, response, scopes)
    assert prediction_scopes['PER-990'] == scopes['PER-001']
    report = score_known_items(label, response, scopes=scopes,
                               prediction_scopes=prediction_scopes)
    assert report['fields']['periods']['date_em'] == {
        'numerator': 1, 'denominator': 1, 'value': 1.0, 'unknown_scope_count': 0,
    }


def test_hwp_storage_stream_alias_matches_only_same_section_paragraph_and_quote():
    from evaluation.pilot_scoring import align_prediction_scopes

    label = json.loads(FIXTURE.read_text())
    truth = label['fields']['periods'][0]
    truth['source_location'].update(
        locator_type='hwp_section', section='BodyText/Section0', paragraph_index=8,
    )
    response = {k: deepcopy(label[k]) for k in ('schema_version', 'fields')}
    prediction = response['fields']['periods'][0]
    prediction['item_id'] = 'PER-990'
    prediction['normalized_value']['start_iso'] = '2026-11-03'
    prediction['source_location'].update(
        locator_type='hwp_section', section='Section0', paragraph_index=8,
    )
    scopes = {item['item_id']: f"gold:{item['item_id']}"
              for values in label['fields'].values() for item in values}

    assert align_prediction_scopes(label, response, scopes)['PER-990'] == scopes[truth['item_id']]
    prediction['source_location']['paragraph_index'] = 4
    assert 'PER-990' not in align_prediction_scopes(label, response, scopes)


def test_image_scope_unit_conversion_requires_known_dimensions_and_nested_boxes():
    from evaluation.pilot_scoring import align_prediction_scopes

    label = json.loads(FIXTURE.read_text())
    truth = label['fields']['periods'][0]
    truth['source_location'].update(locator_type='image_region', image_region={
        'x': 50, 'y': 30, 'width': 25, 'height': 10, 'unit': 'percent',
    })
    response = {k: deepcopy(label[k]) for k in ('schema_version', 'fields')}
    prediction = response['fields']['periods'][0]
    prediction['item_id'] = 'PER-990'
    prediction['source_location'].update(locator_type='image_region', image_region={
        'x': 430, 'y': 340, 'width': 80, 'height': 20, 'unit': 'pixel',
    })
    scopes = {item['item_id']: f"gold:{item['item_id']}"
              for values in label['fields'].values() for item in values}

    assert 'PER-990' not in align_prediction_scopes(label, response, scopes)
    aligned = align_prediction_scopes(
        label, response, scopes, image_dimensions=(800, 1000),
    )
    assert aligned['PER-990'] == scopes[truth['item_id']]

    prediction['source_location']['image_region']['x'] = 700
    assert 'PER-990' not in align_prediction_scopes(
        label, response, scopes, image_dimensions=(800, 1000),
    )


def test_short_quote_is_not_used_when_same_value_has_ambiguous_schedule_scope():
    from evaluation.pilot_scoring import align_prediction_scopes

    label = json.loads(FIXTURE.read_text())
    duplicate = deepcopy(label['fields']['periods'][0])
    duplicate['item_id'] = 'PER-002'
    duplicate['evidence_quote'] = '다른 일정의 2026년 11월 20일까지'
    label['fields']['periods'].append(duplicate)
    response = {k: deepcopy(label[k]) for k in ('schema_version', 'fields')}
    response['fields']['periods'] = [deepcopy(response['fields']['periods'][0])]
    response['fields']['periods'][0]['item_id'] = 'PER-990'
    response['fields']['periods'][0]['evidence_quote'] = '2026년 11월 20일'
    scopes = {i['item_id']: 'scope:' + i['item_id']
              for values in label['fields'].values() for i in values}

    assert 'PER-990' not in align_prediction_scopes(label, response, scopes)


def test_invalid_or_failed_response_ignores_output_scope_annotations_without_crashing():
    label=json.loads(FIXTURE.read_text())
    response={k:deepcopy(label[k]) for k in ('schema_version','fields')}
    scopes={i['item_id']:'scope:'+i['item_id'] for values in label['fields'].values() for i in values}
    response['fields']['periods'][0]['normalized_value']['date_type']='invalid'
    result=score_known_items(label,response,scopes=scopes,prediction_scopes=scopes)
    assert result['response_schema_valid'] is False
    assert result['numerator']==0 and result['denominator']==10
    result=score_known_items(label,response,scopes=scopes,prediction_scopes=scopes,status='failure')
    assert result['numerator']==0 and result['denominator']==10
