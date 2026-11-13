"""예산·안전 경계·정제 범위 보존·청크 원문 복원 회귀."""
from copy import deepcopy
import json
from pathlib import Path

from docx import Document
import pytest

from parser.document_parser import parse_document
from preprocessing import clean_document, preprocess_document, chunk_document, recover_chunk


def cleaned_texts(*texts, reported=True):
    parsed = {'status':'success','file_type':'hwp','result':{'blocks':[
        {'text':text,'location':f'Section0/paragraph_{i+1}'} for i,text in enumerate(texts)]}}
    result = preprocess_document(parsed,document_id='run/doc')
    result['document']['order_status'] = 'reported' if reported else 'unknown'
    return result


def boundaries(*offsets, protected=()):
    return {'basis':'합성 문장의 검수된 경계·조건 연결',
            'sentence_boundaries':list(offsets), 'protected_ranges':list(protected)}


def recover(result, chunk, bounds):
    return recover_chunk(result,document_id='run/doc',chunk_id=chunk['chunk_id'],chunk_range=bounds)


def assert_coverage(result):
    seen = {v['source']['element_id']:[] for v in result['views']}
    for c in result['chunking']['chunks']:
        cursor = 0
        for p in c['parts']:
            assert p['chunk_range']['start'] == cursor
            cursor = p['chunk_range']['end']
            if p['role']=='body':
                seen[p['source']['element_id']].extend(range(p['view_range']['start'],p['view_range']['end']))
                r = recover(result,c,p['chunk_range'])
                assert r['status']=='mapped'
        assert cursor == len(c['text'])
    for e in result['chunking']['excluded']:
        seen[e['source']['element_id']].extend(range(e['cleaned_range']['start'],e['cleaned_range']['end']))
    for d in result['chunking']['deferred']:
        if d['view_range']:
            seen[d['source']['element_id']].extend(range(d['view_range']['start'],d['view_range']['end']))
    for v in result['views']:
        text = v['output'].get('cleaned_text')
        if isinstance(text,str):
            assert sorted(seen[v['source']['element_id']]) == list(range(len(text)))


def test_sentence_chunks_and_original_roundtrip():
    cleaned=cleaned_texts('가 안내.\r\n다음 😀 제출.')
    snapshot=deepcopy(cleaned)
    result=chunk_document(cleaned,budget=9,measure=len,annotations={'element_0':boundaries(6)})
    chunks=result['chunking']['chunks']
    assert len(chunks)==2
    assert all(c['measured_size']<=9 for c in chunks)
    assert [recover(result,c,c['parts'][0]['chunk_range'])['evidence_quote'] for c in chunks] == ['가 안내.\r\n','다음 😀 제출.']
    assert cleaned == snapshot
    assert result['document']==snapshot['document'] and result['views']==snapshot['views']
    assert_coverage(result)


def test_protected_and_nfc_units_deferred():
    cleaned=cleaned_texts('신청한다. 다만 조건.', '\u0344')
    result=chunk_document(cleaned,budget=6,measure=len,annotations={
        'element_0':boundaries(6,protected=[{'start':0,'end':12}]),
        'element_1':boundaries(1)})
    assert len(result['chunking']['deferred'])==1
    assert result['chunking']['deferred'][0]['source']['element_id']=='element_0'
    assert result['chunking']['has_unprocessed_ranges']
    assert not result['chunking']['ready_for_model']
    assert not result['chunking']['document_not_found_allowed']
    tiny=chunk_document(cleaned,budget=1,measure=len,annotations={'element_1':boundaries(1)})
    assert not tiny['chunking']['chunks']
    assert len(tiny['chunking']['deferred'])==2
    assert_coverage(result)
    assert_coverage(tiny)


def test_context_and_synthetic_budget_and_recovery():
    cleaned=cleaned_texts('제목', '첫째. 둘째.')
    cleaned['document']['elements'][0].update(kind='heading',heading_level=1)
    result=chunk_document(cleaned,budget=7,measure=len,
        annotations={'element_1':boundaries(4)},
        contexts={'element_1':{'basis':'확인한 적용 제목','element_ids':['element_0']}})
    chunks=result['chunking']['chunks']
    assert len(chunks)==3
    assert [c['measured_size'] for c in chunks]==[2,7,6]
    p=chunks[2]['parts'][0]
    assert p['role']=='context'
    assert recover(result,chunks[2],p['chunk_range'])['evidence_quote']=='제목'
    assert recover(result,chunks[2],chunks[2]['parts'][1]['chunk_range'])['status']=='synthetic_content'
    assert recover(result,chunks[2],{'start':0,'end':6})['status']=='synthetic_content'
    assert_coverage(result)


def test_unknown_order_and_unconfigured_budget():
    cleaned=cleaned_texts('문단 하나','문단 둘',reported=False)
    result=chunk_document(cleaned)
    assert len(result['chunking']['chunks'])==2
    assert all(c['budget_status']=='not_measured' for c in result['chunking']['chunks'])
    assert not result['chunking']['ready_for_model']
    with pytest.raises(ValueError):
        chunk_document(cleaned,contexts={'element_1':{'basis':'추측 금지','element_ids':['element_0']}})
    assert_coverage(result)


def table_document(tmp_path, *, merged=False, nested=False):
    doc=Document()
    table=doc.add_table(rows=4,cols=2)
    table.cell(0,0).text='항목'
    table.cell(0,1).text='설명'
    table.cell(1,0).text='가'
    table.cell(1,1).text='조건'
    table.cell(2,0).text='나'
    table.cell(2,1).text='서류'
    table.cell(3,0).text='다'
    if merged:
        table.cell(1,0).merge(table.cell(2,0)).text='병합'
    if nested:
        table.cell(3,1).add_table(rows=1,cols=1).cell(0,0).text='중첩'
    path=tmp_path/'table.docx'
    doc.save(path)
    return preprocess_document(parse_document(str(path)),document_id='run/doc')


def test_merged_table_rows_headers_empty_cells_and_nested(tmp_path):
    cleaned=table_document(tmp_path,merged=True,nested=True)
    table_id=cleaned['document']['elements'][0]['element_id']
    headers=[v['source']['element_id'] for v in cleaned['views'] if v['output']['cleaned_text'] in {'항목','설명'}]
    contexts={table_id:{'basis':'첫 행은 검수한 표 머리말','element_ids':headers}}
    result=chunk_document(cleaned,budget=22,measure=len,contexts=contexts)
    slices=[c['table_slice']['row_range'] for c in result['chunking']['chunks']]
    assert slices==[{'start':0,'end':1},{'start':1,'end':3},{'start':3,'end':4}]
    assert all(c['measured_size']<=22 for c in result['chunking']['chunks'])
    assert any(p['role']=='context' for p in result['chunking']['chunks'][1]['parts'])
    assert '중첩' in result['chunking']['chunks'][-1]['text']
    empty_ids={e['element_id'] for e in cleaned['document']['elements'] if e['text']==''}
    assert empty_ids <= set(result['chunking']['chunks'][-1]['structure_refs'])
    assert result['document']==cleaned['document']
    assert_coverage(result)


def test_unknown_grid_atomic_and_oversize_cell(tmp_path):
    cleaned=table_document(tmp_path)
    for e in cleaned['document']['elements']:
        if e['kind']=='cell': e['grid']=None
    result=chunk_document(cleaned,budget=5,measure=len)
    assert not result['chunking']['chunks']
    assert all(d['reason']=='unconfirmed_table_grid' for d in result['chunking']['deferred'])
    whole=chunk_document(cleaned,budget=1000,measure=len)
    assert len(whole['chunking']['chunks'])==1
    assert whole['chunking']['chunks'][0]['table_slice']['row_range'] is None
    assert_coverage(result)
    assert_coverage(whole)


def test_table_exceeded_row_is_deferred_not_split(tmp_path):
    cleaned=table_document(tmp_path,merged=True)
    result=chunk_document(cleaned,budget=6,measure=len)
    assert result['chunking']['deferred']
    assert all(d['reason']=='table_row_over_budget' for d in result['chunking']['deferred'])
    assert_coverage(result)


def test_exclusion_and_mapping_deferred_integration():
    path=Path(__file__).resolve().parents[1]/'docs/examples/parser_document_structures.json'
    case=next(c for c in json.loads(path.read_text()) if 'selection_template' in c)
    cleaned=clean_document(case['output'],document_id='run/doc')
    cleaned['views'][1]['output']['cleaned_text']=None
    result=chunk_document(cleaned,budget=100,measure=len,template=case['selection_template'])
    assert [e['source']['element_id'] for e in result['chunking']['excluded']]==case['expected_excluded']
    assert result['chunking']['deferred'][0]['view_range'] is None
    assert result['chunking']['deferred'][0]['reason']=='mapping_unavailable'
    assert_coverage(result)


def test_cross_page_and_source_identity():
    cleaned=cleaned_texts('앞뒤')
    e=cleaned['document']['elements'][0]
    span=e['source_spans'][0]
    span['text_range']['end']=1
    span['position']['page']=1
    second=deepcopy(span)
    second['text_range']={'start':1,'end':2}
    second['position']['page']=2
    e['source_spans'].append(second)
    result=chunk_document(cleaned,budget=10,measure=len)
    c=result['chunking']['chunks'][0]
    r=recover(result,c,{'start':0,'end':2})
    assert [f['position']['page'] for f in r['source_fragments']]==[1,2]
    assert r['source']=={'document_id':'run/doc','element_id':'element_0'}
    assert recover_chunk(result,document_id='wrong',chunk_id=c['chunk_id'],chunk_range={'start':0,'end':1})['status']=='source_mismatch'
    c['text']='변조'
    assert recover(result,c,{'start':0,'end':1})['status']=='invalid_chunk_mapping'


@pytest.mark.parametrize('budget,measure',[(0,len),(-1,len),(True,len),(2,None),(2,lambda s:-1),(2,lambda s:True),(2,lambda s:None)])
def test_bad_budget_or_counter_rejected(budget,measure):
    with pytest.raises(ValueError): chunk_document(cleaned_texts('본문'),budget=budget,measure=measure)


def test_long_input_and_no_arbitrary_sentence_detection():
    text='조건. '*1500
    cleaned=cleaned_texts(text)
    deferred=chunk_document(cleaned,budget=20,measure=len)
    assert len(deferred['chunking']['deferred'])==1
    result=chunk_document(cleaned,budget=20,measure=len,
                          annotations={'element_0':boundaries(*range(4,len(text),4))})
    assert len(result['chunking']['chunks'])==300
    assert_coverage(result)


def test_failure_passthrough():
    failure={'status':'failure','error':{'code':'OCR_FAILED'}}
    assert chunk_document(failure)==failure


@pytest.mark.parametrize('damage',['null_output','missing_output','missing_text'])
def test_unavailable_mapping_without_text_remains_deferred(damage):
    cleaned=cleaned_texts('원문')
    if damage=='null_output': cleaned['views'][0]['output']=None
    elif damage=='missing_output': del cleaned['views'][0]['output']
    else: del cleaned['views'][0]['output']['cleaned_text']
    result=chunk_document(cleaned,budget=10,measure=len)
    assert not result['chunking']['chunks']
    assert result['chunking']['deferred'][0]['view_range'] is None
    assert not result['chunking']['ready_for_model']


def test_public_runtime_examples():
    path=Path(__file__).resolve().parents[1]/'docs/examples/document_chunking_examples.json'
    for case in json.loads(path.read_text())['runtime_cases']:
        result=chunk_document(cleaned_texts(case['raw']),budget=case['budget'],measure=len,
            annotations={'element_0':boundaries(*case['sentence_boundaries'])})
        assert [c['text'] for c in result['chunking']['chunks']]==case['expected_chunks']
        assert [d['view_range'] for d in result['chunking']['deferred']]==case['expected_deferred']
        assert_coverage(result)


@pytest.mark.parametrize('damage',['null_output','missing_output','missing_text','invalid_segment','null_segments'])
def test_deferred_mapping_does_not_read_stale_boundary_annotations(damage):
    cleaned=cleaned_texts('첫째. 둘째.', '정상 본문')
    view=cleaned['views'][0]
    if damage=='null_output': view['output']=None
    elif damage=='missing_output': del view['output']
    elif damage=='missing_text': del view['output']['cleaned_text']
    elif damage=='invalid_segment': view['output']['segments']=[{'operation':'replace'}]
    else: view['output']['segments']=None
    snapshot=deepcopy(cleaned)
    result=chunk_document(cleaned,budget=10,measure=len,
                          annotations={'element_0':boundaries(4)})
    assert len(result['chunking']['deferred'])==1
    deferred=result['chunking']['deferred'][0]
    assert deferred['source']['element_id']=='element_0'
    assert deferred['reason']=='mapping_unavailable'
    assert deferred['view_range']==(None if damage in {'null_output','missing_output','missing_text'} else {'start':0,'end':7})
    assert [c['text'] for c in result['chunking']['chunks']]==['정상 본문']
    assert not result['chunking']['ready_for_model']
    assert not result['chunking']['document_not_found_allowed']
    assert cleaned==snapshot
