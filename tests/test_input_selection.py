"""검수된 반복만 제외하고 본문·원문·매핑을 보존하는지 확인한다."""
from copy import deepcopy
import json
from pathlib import Path

import pymupdf
import pytest

from parser.document_parser import parse_document
from preprocessing import clean_document, preprocess_document, select_model_input


@pytest.fixture
def example():
    path = Path(__file__).resolve().parents[1] / 'docs/examples/parser_document_structures.json'
    case = next(c for c in json.loads(path.read_text()) if 'selection_template' in c)
    return case


def excluded(result):
    return [e for e in result['input_selection']['entries'] if e['role'] == 'excluded']


def test_switch_and_original_recovery(example):
    cleaned = clean_document(example['output'], document_id='run/doc')
    snapshot = deepcopy(cleaned)
    template = example['selection_template']
    off = select_model_input(cleaned, template=template, enabled=False)
    on = select_model_input(cleaned, template=template)
    assert not excluded(off)
    assert [e['source']['element_id'] for e in excluded(on)] == example['expected_excluded']
    assert on['document'] == off['document'] == snapshot['document']
    assert on['views'] == off['views'] == snapshot['views']
    by_id = {e['element_id']: e for e in cleaned['document']['elements']}
    for entry in excluded(on):
        original = by_id[entry['source']['element_id']]
        evidence = entry['exclusion']['evidence']
        assert evidence['evidence_quote'] == original['text']
        assert evidence['source_fragments'][0]['position'] == original['source_spans'][0]['position']
        assert entry['exclusion']['confirmed_pages'] == [1, 2]
    remaining = [by_id[e['source']['element_id']]['text'] for e in on['input_selection']['entries'] if e['role']=='body']
    assert remaining.count('합성 기관 안내') == 2
    for text in ('신청 마감 2027-05-20', '신청 대상: 청년', '제출 서류: 신청서', '깨진 � 문자', '합성 기관 안내 본문 조건'):
        assert remaining.count(text) == 2
    on['views'][0]['output']['cleaned_text'] = '변경'
    excluded(on)[0]['exclusion']['rule']['cleaned_text'] = '변경'
    assert cleaned == snapshot
    assert template['rules'][0]['cleaned_text'] == '합성 기관 안내'


@pytest.mark.parametrize('change', ['same_page','missing_region','outside_band','outside_surface','nan', 'wrong_page','unknown_surface','missing_size','cross_page','table_child'])
def test_unconfirmed_geometry_or_structure_keeps_text(example, change):
    source = deepcopy(example['output'])
    for e in source['elements']:
        if e['text'] != '합성 기관 안내':
            continue
        pos = e['source_spans'][0]['position']
        if change == 'missing_region': pos['region'] = None
        elif change == 'outside_band': pos['region']['y'] = 95
        elif change == 'outside_surface': pos['region']['width'] = 999
        elif change == 'nan': pos['region']['x'] = float('nan')
        elif change == 'wrong_page': pos['page'] = 99
        elif change == 'unknown_surface': pos['surface_id'] = 'missing'
        elif change == 'table_child': e['parent_id'] = 'table'
        elif change == 'cross_page':
            first = e['source_spans'][0]
            second = deepcopy(first)
            first['text_range']['end'] = 1
            second['text_range']['start'] = 1
            second['position']['page'] = 3
            e['source_spans'].append(second)
    if change == 'same_page':
        for s in source['surfaces']: s['page'] = 1
        for e in source['elements']: e['source_spans'][0]['position']['page'] = 1
    if change == 'missing_size':
        for s in source['surfaces']: s['height'] = None
    result = select_model_input(clean_document(source,document_id='d'),template=example['selection_template'])
    assert all(e['exclusion']['rule_id'] != 'header' for e in excluded(result))


def test_corrupt_text_is_never_excluded_even_if_registered(example):
    template = deepcopy(example['selection_template'])
    template['rules'][0]['cleaned_text'] = '깨진 � 문자'
    result = select_model_input(clean_document(example['output'],document_id='d'),template=template)
    assert all(e['exclusion']['rule_id'] != 'header' for e in excluded(result))


def test_missing_template_disabled_and_unreviewed(example):
    cleaned = clean_document(example['output'],document_id='d')
    assert not excluded(select_model_input(cleaned))
    template = deepcopy(example['selection_template'])
    template['reviewed'] = False
    with pytest.raises(ValueError): select_model_input(cleaned,template=template)
    assert not excluded(select_model_input(cleaned,template=template,enabled=False))


def test_bad_mapping_deferred_and_not_counted_as_repeat(example):
    cleaned = clean_document(example['output'],document_id='d')
    cleaned['views'][0]['output']['segments'] = []
    result = select_model_input(cleaned,template=example['selection_template'])
    assert result['input_selection']['entries'][0]['role'] == 'deferred'
    assert all(e['exclusion']['rule_id'] != 'header' for e in excluded(result))


def test_all_original_spans_checked_including_deleted_suffix(example):
    source = deepcopy(example['output'])
    contexts = {}
    for e in source['elements']:
        if e['text'] == '합성 기관 안내':
            length = len(e['text'])
            e['text'] += '  '
            suffix = deepcopy(e['source_spans'][0])
            suffix['text_range'] = {'start':length,'end':length+2}
            suffix['position']['region']['y'] = 300
            e['source_spans'].append(suffix)
            contexts[e['element_id']] = '합성 일반 문장 검수'
    cleaned = clean_document(source,document_id='d',prose_contexts=contexts)
    assert cleaned['views'][0]['output']['cleaned_text'] == '합성 기관 안내'
    result = select_model_input(cleaned,template=example['selection_template'])
    assert all(e['exclusion']['rule_id'] != 'header' for e in excluded(result))


def test_synthetic_pdf_parser_integration(tmp_path):
    path = tmp_path/'notice.pdf'
    with pymupdf.open() as pdf:
        for _ in range(3):
            page = pdf.new_page(width=600,height=800)
            page.insert_text((30,30),'SYNTHETIC HEADER')
            page.insert_text((30,300),'Deadline 2027-05-20')
        pdf.save(path)
    template = {'template_id':'synthetic','reviewed':True,'review_basis':'기관 표제만 검수', 'rules':[
        {'rule_id':'header','meaning_free':True,'cleaned_text':'SYNTHETIC HEADER','edge':'top','fraction':0.1}]}
    cleaned = preprocess_document(parse_document(str(path)),document_id='d')
    selected = select_model_input(cleaned,template=template)
    assert len(excluded(selected)) == 3
    assert len([e for e in selected['input_selection']['entries'] if e['role']=='body']) == 3


def test_duplicate_surface_id_and_missing_view_rejected(example):
    cleaned = clean_document(example['output'],document_id='d')
    broken = deepcopy(cleaned)
    broken['document']['surfaces'].append(deepcopy(broken['document']['surfaces'][0]))
    with pytest.raises(ValueError): select_model_input(broken)
    broken = deepcopy(cleaned)
    broken['views'].pop()
    with pytest.raises(ValueError): select_model_input(broken)


def test_failure_passthrough():
    failure={'status':'failure','error':{'code':'OCR_FAILED'}}
    assert select_model_input(failure) == failure


def test_normalized_whole_text_match_and_empty_element(example):
    source = deepcopy(example['output'])
    template = deepcopy(example['selection_template'])
    template['rules'][0]['cleaned_text'] = '가 기관 안내'
    contexts = {}
    for e in source['elements']:
        if e['text'] == '합성 기관 안내':
            e['text'] = '가  기관 안내  '
            e['source_spans'][0]['text_range']['end'] = len(e['text'])
            contexts[e['element_id']] = '합성 일반 문장'
    empty = deepcopy(source['elements'][0])
    empty.update(element_id='empty',text='')
    empty['source_spans'][0]['text_range'] = {'start':0,'end':0}
    source['elements'].append(empty)
    result = select_model_input(clean_document(source,document_id='d',prose_contexts=contexts),template=template)
    headers = [e for e in excluded(result) if e['exclusion']['rule_id']=='header']
    assert len(headers) == 2
    assert all(e['exclusion']['evidence']['evidence_quote'] == '가  기관 안내' for e in headers)
    assert result['input_selection']['entries'][-1]['role'] == 'empty'


@pytest.mark.parametrize('file_type', ['docx','hwp','image'])
def test_logical_or_single_image_formats_are_preserved(example,file_type):
    source=deepcopy(example['output'])
    source['file_type']=file_type
    result=select_model_input(clean_document(source,document_id='d'),template=example['selection_template'])
    assert not excluded(result)


@pytest.mark.parametrize('damage', ['null','missing_text','missing_output'])
@pytest.mark.parametrize('enabled', [True, False])
def test_unavailable_text_is_deferred_without_inventing_range(example, damage, enabled):
    from preprocessing import repair_mapping
    cleaned = clean_document(example['output'],document_id='d')
    view = cleaned['views'][0]
    if damage == 'null': view['output']['cleaned_text'] = None
    elif damage == 'missing_text': del view['output']['cleaned_text']
    else: del view['output']
    # 10-2의 복구 불가 결과와 손상 뷰 직접 입력 모두 안전하게 보류한다.
    for repaired in (False, True):
        current = deepcopy(cleaned)
        if repaired:
            current['views'][0] = repair_mapping(view, current['document']['elements'][0],document_id='d')
        snapshot = deepcopy(current)
        result = select_model_input(current,template=example['selection_template'],enabled=enabled)
        entry = result['input_selection']['entries'][0]
        assert entry['role'] == 'deferred'
        assert entry['cleaned_range'] is None
        assert entry['note']
        assert current == snapshot
        assert all(e['exclusion']['rule_id'] != 'header' for e in excluded(result))
