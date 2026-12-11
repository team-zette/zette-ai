"""사람 검수 초안의 완전성·원본 보존·비공개 저장 회귀 검증."""

from copy import deepcopy
import json
import hashlib
from pathlib import Path
import shutil
import subprocess

import pytest

from evaluation.scripts import build_review as builder
from evaluation import label_proposals as proposals


ROOT = Path(__file__).resolve().parents[1]


def example():
    return json.loads((ROOT / "evaluation/examples/synthetic_example.json").read_text())


def parsed():
    return {"status": "success", "file_type": "hwp", "result": {"blocks": [
        {"text": "공개 합성 문맥", "location": "Section0/paragraph_1"}]}}


def test_all_items_are_pending_and_originals_are_preserved():
    label = example()
    snapshot = deepcopy(label)
    review = builder.build_document_review(label, parsed(), source_sha256="a" * 64, label_sha256="b" * 64)
    assert label == snapshot
    assert len(review["items"]) == 10
    assert sum(review["automatic_summary"]["categories"].values()) == 10
    assert review["status"] == "pending"
    assert review["reviewer"] == ""
    assert review["reviewed_at"] is None
    for item in review["items"]:
        assert item["decision"] == "pending"
        assert item["corrected_item"] is None
        assert item["scope"] == ""
        assert item["proposed_scope"]
        assert item["diagnostic"]["semantic_validation"] == "human_review_required"


def test_duplicate_candidates_stay_in_same_field_and_are_not_merged():
    label = example()
    original = label["fields"]["eligibility_conditions"][0]
    duplicate = deepcopy(original)
    duplicate["item_id"] = "EL-002"
    label["fields"]["eligibility_conditions"].append(duplicate)
    duplicates = builder.duplicate_candidates(label["fields"])
    assert duplicates["EL-001"] == ["EL-002"]
    assert duplicates["EL-002"] == ["EL-001"]
    review = builder.build_document_review(label, parsed(), source_sha256="a" * 64, label_sha256="b" * 64)
    assert len(review["items"]) == 11
    assert review["automatic_summary"]["duplicate_candidate_items"] == 2


def test_existing_review_is_never_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "PRIVATE_ROOT", tmp_path)
    review = builder.build_document_review(example(), parsed(), source_sha256="a" * 64, label_sha256="b" * 64)
    path = tmp_path / "synthetic_review.json"
    builder.write_review(path, review)
    existing = json.loads(path.read_text())
    existing["items"][0]["review_note"] = "사람이 남긴 공개 합성 메모"
    path.write_text(json.dumps(existing))
    before = path.read_bytes()
    assert builder.write_review(path, review)["items"][0]["review_note"] == existing["items"][0]["review_note"]
    assert path.read_bytes() == before
    review["label_sha256"] = "c" * 64
    with pytest.raises(ValueError):
        builder.write_review(path, review)


def test_output_escape_and_symlinks_are_rejected(tmp_path, monkeypatch):
    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setattr(builder, "PRIVATE_ROOT", private)
    with pytest.raises(ValueError):
        builder._safe_target(tmp_path / "public.json")
    (private / "link.json").symlink_to(tmp_path / "public.json")
    with pytest.raises(ValueError):
        builder._safe_target(private / "link.json")


def test_html_escapes_script_terminators_and_keeps_network_disabled():
    review = builder.build_document_review(example(), parsed(), source_sha256="a" * 64, label_sha256="b" * 64)
    review["title"] = '</script><script>alert("synthetic")</script>'
    html = builder.build_review_html([review])
    assert '</script><script>alert' not in html
    assert "connect-src 'none'" in html
    assert 'data-correct=' in html
    assert 'human_label_review_results.json' in html


def test_failed_parser_keeps_full_review_denominator():
    review = builder.build_document_review(example(), {"status": "failure"}, source_sha256="a" * 64, label_sha256="b" * 64)
    assert len(review["items"]) == 10
    assert review["automatic_summary"]["categories"] == {"parse_failed": 10}
    assert all(i["decision"] == "pending" for i in review["items"])


@pytest.mark.parametrize("damage", ["missing", "changed_original", "false_confirmed", "decision", "date", "source_path"])
def test_reused_review_rejects_missing_or_forged_state(tmp_path, monkeypatch, damage):
    monkeypatch.setattr(builder, "PRIVATE_ROOT", tmp_path)
    review = builder.build_document_review(example(), parsed(), source_sha256="a" * 64, label_sha256="b" * 64)
    damaged = deepcopy(review)
    if damage == "missing":
        damaged["items"].pop()
    elif damage == "changed_original":
        damaged["items"][0]["original_item"]["source_value"] = "변경된 합성값"
    elif damage == "false_confirmed":
        damaged["status"] = "confirmed"
    elif damage == "decision":
        damaged["items"][0]["decision"] = "approved"
    elif damage == "source_path":
        damaged["source_file"] = "evaluation/documents/originals/wrong.txt"
    else:
        damaged["items"][0].update(decision="approved", scope="synthetic", reviewer="합성 검수자", reviewed_at="2026-02-31")
    path = tmp_path / "review.json"
    path.write_text(json.dumps(damaged))
    with pytest.raises(ValueError):
        builder.write_review(path, review)


def test_cross_document_common_expression_is_separate_from_duplicates():
    first = builder.build_document_review(example(), parsed(), source_sha256="a" * 64, label_sha256="b" * 64)
    second = deepcopy(first)
    second["document_id"] = "SECOND-SYNTHETIC"
    assert builder.link_cross_document_repeats([first, second]) > 0
    assert first["items"][0]["cross_document_repeat_candidates"] == [
        {"document_id": "SECOND-SYNTHETIC", "item_id": first["items"][0]["item_id"]}]
    assert not first["items"][0]["duplicate_candidate_ids"]
    assert first["status"] == second["status"] == "pending"


def review_fixture(*, document_id=None):
    review = builder.build_document_review(example(), parsed(), source_sha256="a" * 64, label_sha256="b" * 64)
    if document_id is not None:
        review["document_id"] = document_id
    return review


def mark_review_item(item, decision="approved"):
    item.update(decision=decision, scope="합성 범위:" + item["item_id"],
                reviewer="가상 검수자", reviewed_at="2026-12-03")
    if decision == "corrected":
        item["corrected_item"] = deepcopy(item["original_item"])
        item["corrected_item"]["source_value"] = "공개 합성 수정안"


def review_bundle(reviews):
    return {"artifact_kind": "human_label_review_bundle", "review_schema_version": "1.0.0", "reviews": reviews}


def test_restore_bundle_preserves_partial_human_work_without_changing_inputs():
    first, second = review_fixture(), review_fixture(document_id="SECOND-SYNTHETIC")
    mark_review_item(first["items"][0])
    supplied = deepcopy(second)
    supplied["items"][0].update(correction_draft="{진행 중 합성 초안", review_note="사람의 미완료 합성 메모")
    mark_review_item(supplied["items"][1], "corrected")
    before = deepcopy((first, second, supplied))
    result = builder.restore_bundle(review_bundle([supplied]), [first, second])
    assert result == [first, supplied]
    assert (first, second, supplied) == before
    assert result[0]["status"] == result[1]["status"] == "pending"
    assert builder.restore_bundle(review_bundle(deepcopy(result)), result) == result


@pytest.mark.parametrize("decision", ["approved", "corrected"])
def test_restore_bundle_rejects_conflicting_completed_human_decisions(decision):
    current = review_fixture()
    mark_review_item(current["items"][0], decision)
    incoming = deepcopy(current)
    incoming["items"][0]["review_note"] = "기존 완료 기록과 충돌하는 합성 메모"
    with pytest.raises(ValueError):
        builder.restore_bundle(review_bundle([incoming]), [current])


NODE_REVIEW_HARNESS = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const decode=s=>s.replace(/&quot;/g,'"').replace(/&#39;/g,"'").replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&amp;/g,'&');
const escapeRegExp=s=>s.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
function boot(options={}){return bootFromHtml(html,options);}
function bootFromHtml(pageHtml,options={}){
  const source=pageHtml.slice(pageHtml.indexOf('<script>')+8,pageHtml.lastIndexOf('</script>'));
  const nodes={},selectors={},handlers={},windowHandlers={},focuses=[],scrolls=[],downloads=[],confirmations=[];
  const store=options.store||{};const answers=[];let failSet=!!options.failSet;
  const optionsHtml=pageHtml.match(/<select id="filter">([\s\S]*?)<\/select>/)[1];
  const defaultFilter=optionsHtml.match(/<option[^>]*value="([^"]+)"[^>]*selected/)?.[1]||optionsHtml.match(/value="([^"]+)"/)[1];
  function node(id){
    if(id.startsWith('item-')&&!nodes.cards?.innerHTML.includes(`id="${id}"`))return null;
    if(!nodes[id]){
      let content='';
      nodes[id]={id,value:id==='filter'?defaultFilter:'',textContent:'',hidden:false,dataset:{},
        get innerHTML(){return content;},set innerHTML(value){content=value;if(id==='cards'||id==='proposal-cards')for(const key of Object.keys(selectors))delete selectors[key];},
        insertAdjacentHTML(_,value){content+=value;},focus(){focuses.push(id);},scrollIntoView(){scrolls.push(id);}};
    }
    return nodes[id];
  }
  function query(selector){
    if(selectors[selector])return selectors[selector];
    const m=selector.match(/^\[([a-z-]+)="([^"]+)"\]$/);if(!m)return null;
    const body=(nodes.cards?.innerHTML||'')+(nodes['proposal-cards']?.innerHTML||'');
    const start=new RegExp('<(input|textarea|select|p|span)[^>]*'+escapeRegExp(m[1])+'="'+escapeRegExp(m[2])+'"[^>]*>').exec(body);
    if(!start)return null;
    const tag=start[1],rest=body.slice(start.index+start[0].length);
    const value=tag==='input'?decode(start[0].match(/\bvalue="([^"]*)"/)?.[1]||''):
      tag==='textarea'?decode(rest.slice(0,rest.indexOf('</textarea>'))):'';
    return selectors[selector]={value,textContent:'',className:'',dataset:{}};
  }
  const blobs=new Map();let serial=0;
  const ctx=vm.createContext({structuredClone,console,Blob,
    URL:{createObjectURL(blob){const key='blob:synthetic-'+(++serial);blobs.set(key,blob);return key;},revokeObjectURL(){}},
    setTimeout(fn){fn();return 0;},
    window:{confirm(message){confirmations.push(message);return answers.length?answers.shift():true;},
      addEventListener(event,handler){(windowHandlers[event]??=[]).push(handler);}},
    localStorage:{getItem:key=>store[key]??null,setItem(key,value){if(failSet)throw Error('synthetic storage quota');store[key]=value;}},
    document:{getElementById:node,querySelector:query,
      addEventListener(event,handler){(handlers[event]??=[]).push(handler);},
      createElement(){return {click(){downloads.push({name:this.download,blob:blobs.get(this.href)});}};}}});
  vm.runInContext(source,ctx);
  const evaluate=code=>vm.runInContext(code,ctx);
  const plain=code=>JSON.parse(JSON.stringify(evaluate(code)));
  function event(type,target){for(const handler of handlers[type]||[])handler({target});}
  function edit(kind,key,value){const selector=`[data-${kind}="${key}"]`,el=query(selector)||{dataset:{}};
    el.value=value;el.dataset={[kind]:key};event('input',el);return el;}
  function filter(value){const el=node('filter');el.value=value;event('change',el);}
  function identity(){node('reviewer').value='가상 검수자';node('date').value='2026-12-03';}
  async function importReviews(reviews,workspace){const payload={artifact_kind:'human_label_review_bundle',review_schema_version:'1.0.0',reviews,...(workspace===undefined?{}:{proposal_review_workspace:workspace})};
    await node('import').onchange({target:{files:[{text:async()=>JSON.stringify(payload)}],value:'synthetic.json'}});}
  async function downloadData(index=downloads.length-1){return JSON.parse(await downloads[index].blob.text());}
  function unload(){const e={prevented:false,preventDefault(){this.prevented=true;},returnValue:undefined};
    for(const handler of windowHandlers.beforeunload||[])handler(e);return e;}
  return {ctx,evaluate,plain,node,query,event,edit,filter,identity,importReviews,downloadData,unload,
    store,answers,downloads,confirmations,focuses,scrolls,setFailSet(value){failSet=value;}};
}
(async()=>{__SCENARIO__})().catch(error=>{console.error(error.stack);process.exitCode=1;});
'''


def run_review_js(tmp_path, reviews, scenario, **html_options):
    node = shutil.which("node")
    if node is None:
        pytest.skip("JavaScript 동작 검증에 Node.js 필요")
    html_path = tmp_path / "synthetic-review.html"
    html_path.write_text(builder.build_review_html(reviews, **html_options))
    harness = NODE_REVIEW_HARNESS.replace("__SCENARIO__", "await (async()=>{\n" + scenario + "\n})();")
    result = subprocess.run([node, "-e", harness, str(html_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_html_filters_counts_and_unfinished_drafts_remain_distinct(tmp_path):
    review = review_fixture()
    categories = ["quote_not_found", "quote_elsewhere", "quote_without_checkable_locator", "quote_at_locator",
                  "no_quote", "parse_failed", "external_context", "quote_at_locator", "quote_at_locator", "quote_at_locator"]
    for item, category in zip(review["items"], categories):
        item["diagnostic"]["category"] = category
    review["items"][7]["duplicate_candidate_ids"] = ["SYNTHETIC-DUPLICATE"]
    review["items"][8]["cross_document_repeat_candidates"] = [{"document_id": "SECOND", "item_id": "SYNTHETIC"}]
    mark_review_item(review["items"][3])
    run_review_js(tmp_path, [review], r'''
const e=boot();
assert.strictEqual(e.node('filter').value,'pending');
assert.strictEqual(e.evaluate('visibleRows().length'),9);
assert.strictEqual(e.evaluate('counts(reviews[0].items).approved'),1);
assert(e.node('cards').innerHTML.includes('../../examples/synthetic_notice.txt'));
e.filter('attention');assert.strictEqual(e.evaluate('visibleRows().length'),10);
assert(e.evaluate('visibleRows().slice(0,2).every(x=>priority(x.i)===0)'));
e.filter('diagnostic');assert.strictEqual(e.evaluate('visibleRows().length'),7);
e.filter('location');assert.strictEqual(e.evaluate('visibleRows().length'),2);
e.filter('quote_not_found');assert.strictEqual(e.evaluate('visibleRows().length'),1);
e.filter('duplicate');assert.strictEqual(e.evaluate('visibleRows().length'),1);
e.filter('cross');assert.strictEqual(e.evaluate('visibleRows().length'),1);
e.filter('done');assert.strictEqual(e.evaluate('visibleRows().length'),1);
e.filter('all');assert.strictEqual(e.evaluate('visibleRows().length'),10);
assert(e.node('progress').textContent.includes('현재 표시 10'));
''')


def test_html_unfinished_draft_queue_does_not_count_as_completed(tmp_path):
    label = example()
    extra = deepcopy(label["fields"]["eligibility_conditions"][0])
    extra["item_id"] = "EL-002"
    label["fields"]["eligibility_conditions"].append(extra)
    review = builder.build_document_review(label, parsed(), source_sha256="a" * 64, label_sha256="b" * 64)
    for index, item in enumerate(review["items"]):
        item["correction_draft"] = "{진행 중 합성 초안" if index == 0 else json.dumps(item["original_item"], ensure_ascii=False)
    deferred = deepcopy(review)
    deferred['document_id'] = 'DEFERRED-SYNTHETIC'
    for item in deferred['items'][:4]:
        mark_review_item(item, 'deferred')
    deferred['items'] = deferred['items'][:4]
    run_review_js(tmp_path, [review, deferred], r'''
const e=boot();e.filter('draft');
assert.strictEqual(e.evaluate('visibleRows().length'),11);
assert.strictEqual(e.evaluate('reviews[0].items.filter(hasUnfinishedDraft).length'),11);
assert.strictEqual(e.evaluate('counts(reviews[0].items).done'),0);
assert.strictEqual(e.evaluate('counts(reviews[0].items).pending'),11);
assert.strictEqual(e.evaluate('reviews[0].status'),'pending');
assert(e.node('summary').innerHTML.includes('미완료 11'));
assert(e.node('cards').innerHTML.includes('수정안 저장·판정 완료'));
''')


def test_html_live_draft_error_pending_invalidation_and_navigation_guard(tmp_path):
    run_review_js(tmp_path, [review_fixture()], r'''
const e=boot();e.identity();e.filter('all');
e.evaluate("record(0,0,'approved')");
assert.strictEqual(e.evaluate('reviews[0].items[0].decision'),'approved');
const before=e.node('cards').innerHTML;
e.edit('correction','0:0','{\nitem_id: }');
assert.strictEqual(e.evaluate('reviews[0].items[0].decision'),'pending');
assert.strictEqual(e.evaluate('reviews[0].items[0].reviewer'),'');
assert.strictEqual(e.node('cards').innerHTML,before,'문자 입력은 전체 카드 재렌더로 caret를 잃으면 안 됨');
assert(e.query('[data-state="0:0"]').textContent.includes('미검수'));
assert(e.query('[data-json-error="0:0"]').textContent.includes('JSON 문법 오류'));
assert(e.evaluate('draftError(reviews[0].items[0].correction_draft)').includes('2행 1열'));
assert(e.evaluate("draftError('{\\n')").includes('2행 1열'));
assert.strictEqual(e.evaluate('counts(reviews[0].items).done'),0);
assert(e.evaluate('dirtyDrafts.has("0:0")'));
assert.throws(()=>e.evaluate("record(0,0,'corrected')"));
const valid=e.plain('reviews[0].items[0].original_item');valid.source_value='공개 합성 수정안';
e.edit('correction','0:0',JSON.stringify(valid));
assert.strictEqual(e.evaluate('draftError(reviews[0].items[0].correction_draft)'),null);
assert(e.query('[data-json-error="0:0"]').textContent.includes('JSON 문법 통과'));
e.answers.push(false);e.filter('pending');assert.strictEqual(e.node('filter').value,'all');
assert.strictEqual(e.evaluate('reviews[0].items[0].correction_draft'),JSON.stringify(valid));
e.answers.push(true);e.filter('pending');assert.strictEqual(e.node('filter').value,'pending');
e.evaluate("record(0,0,'corrected')");
assert.strictEqual(e.evaluate('reviews[0].items[0].decision'),'corrected');
assert.strictEqual(e.evaluate('reviews[0].items[0].corrected_item.source_value'),'공개 합성 수정안');
assert.strictEqual(e.evaluate('dirtyDrafts.size'),0);
assert.strictEqual(e.evaluate('reviews[0].status'),'pending');
''')


def test_html_export_import_roundtrip_partial_bundle_and_completed_conflict(tmp_path):
    first, second = review_fixture(), review_fixture(document_id="SECOND-SYNTHETIC")
    run_review_js(tmp_path, [first, second], r'''
const e=boot();e.identity();
e.evaluate("record(0,0,'approved')");
const first=e.plain('reviews[0]');
const partial=e.plain('[reviews[1]]');
Object.assign(partial[0].items[0],{decision:'deferred',reviewer:'가상 검수자',reviewed_at:'2026-12-03',review_note:'공개 합성 판단 보류'});
await e.importReviews(partial);
assert.deepStrictEqual(e.plain('reviews[0]'),first);
assert.strictEqual(e.evaluate('reviews[1].items[0].decision'),'deferred');
const before=e.plain('reviews');e.node('export').onclick();
const exported=await e.downloadData();
assert.strictEqual(exported.artifact_kind,'human_label_review_bundle');
assert.strictEqual(exported.review_schema_version,'1.0.0');
assert.deepStrictEqual(exported.reviews,before);
assert.strictEqual(e.evaluate('unexported'),false);
await e.importReviews(exported.reviews);assert.deepStrictEqual(e.plain('reviews'),before);
const conflict=e.plain('[reviews[0]]');conflict[0].items[0].review_note='충돌하는 공개 합성 메모';
await e.importReviews(conflict);
assert.deepStrictEqual(e.plain('reviews'),before);
assert(e.node('error').textContent.includes('충돌'));
''')


def test_html_pending_conflict_cancel_or_backup_preserves_previous_draft(tmp_path):
    run_review_js(tmp_path, [review_fixture()], r'''
const e=boot();e.filter('all');
e.edit('correction','0:0','{현재 미완료 합성 초안');
const current=e.plain('reviews'),incoming=e.plain('initial');
incoming[0].items[0].review_note='가져오는 공개 합성 메모';
e.answers.push(false);await e.importReviews(incoming);
assert.deepStrictEqual(e.plain('reviews'),current);assert.strictEqual(e.downloads.length,0);
e.answers.push(true,false);await e.importReviews(incoming);
assert.deepStrictEqual(e.plain('reviews'),current,'이동 취소 시 현재 초안을 유지해야 함');
assert.strictEqual(e.downloads[0].name,'human_label_review_before_import.json');
assert.deepStrictEqual((await e.downloadData(0)).reviews,current);
e.answers.push(true,true);await e.importReviews(incoming);
assert.deepStrictEqual(e.plain('reviews'),incoming);
assert.strictEqual(e.evaluate('dirtyDrafts.size'),0);
assert.deepStrictEqual((await e.downloadData()).reviews,current);
''')


def test_html_storage_failure_restore_and_protected_conflicting_cache(tmp_path):
    run_review_js(tmp_path, [review_fixture()], r'''
const first=boot();first.edit('note','0:0','브라우저에 보존한 공개 합성 메모');
const restored=boot({store:first.store});
assert.strictEqual(restored.evaluate('reviews[0].items[0].review_note'),'브라우저에 보존한 공개 합성 메모');
assert.strictEqual(restored.evaluate('reviews[0].items[0].decision'),'pending');
assert.strictEqual(restored.evaluate('unexported'),true);
assert.strictEqual(restored.unload().prevented,true,'새로고침 뒤에도 내보내기 필요 경고 유지');
assert.strictEqual(JSON.parse(restored.store[restored.evaluate('storageKey')]).needs_export,true);
restored.node('export').onclick();
assert.strictEqual(JSON.parse(restored.store[restored.evaluate('storageKey')]).needs_export,false);
const exportedReload=boot({store:restored.store});
assert.deepStrictEqual(exportedReload.plain('reviews'),restored.plain('reviews'));
assert.strictEqual(exportedReload.evaluate('unexported'),false);
assert.strictEqual(exportedReload.unload().prevented,false,'내보낸 기록의 새로고침은 불필요 경고를 만들지 않음');
const blocked=boot({failSet:true});blocked.edit('note','0:0','저장 실패 시에도 메모리에 유지할 공개 합성 메모');
assert.strictEqual(blocked.evaluate('storageFailed'),true);
assert(blocked.node('save-status').textContent.includes('실패'));
assert(blocked.unload().prevented);
blocked.node('export').onclick();
assert.strictEqual((await blocked.downloadData()).reviews[0].items[0].review_note,'저장 실패 시에도 메모리에 유지할 공개 합성 메모');
const approved=boot();approved.identity();approved.evaluate("record(0,0,'approved')");
const htmlWithApproved=approved.plain('reviews');
const originalInitial=approved.plain('initial');
// 같은 VM의 초기 확정 상태를 바꾸는 대신 HTML 초기 JSON만 합성 완료 기록으로 교체한다.
const originalHtml=html;
const approvedSource='const initial='+JSON.stringify(htmlWithApproved)+';';
const approvedHtml=originalHtml.replace(/const initial=[\s\S]*?;\nlet reviews=/,approvedSource+'\nlet reviews=');
const key='zette-review:'+htmlWithApproved.map(d=>d.label_sha256).join(':');
const conflictingStore={[key]:JSON.stringify({reviews:originalInitial,reviewer:'',date:''})};
const saved=conflictingStore[key];
const protectedEnv=bootFromHtml(approvedHtml,{store:conflictingStore});
assert.strictEqual(protectedEnv.evaluate('recoveryProtected'),true);
assert.strictEqual(protectedEnv.evaluate('reviews[0].items[0].decision'),'approved');
protectedEnv.edit('note','0:1','캐시 충돌 후 새 공개 합성 메모');
assert.strictEqual(conflictingStore[key],saved);
protectedEnv.node('recovery').onclick();assert.strictEqual(protectedEnv.downloads[0].name,'human_label_review_recovery.localstorage.json');
assert.deepStrictEqual((await protectedEnv.downloadData()).reviews,originalInitial);
protectedEnv.answers.push(false);protectedEnv.node('recovery-ack').onclick();
assert.strictEqual(protectedEnv.evaluate('recoveryProtected'),true);
protectedEnv.answers.push(true);protectedEnv.node('recovery-ack').onclick();
assert.strictEqual(protectedEnv.evaluate('recoveryProtected'),false);
assert.strictEqual(protectedEnv.evaluate('storageFailed'),false);
assert.notStrictEqual(conflictingStore[key],saved);
''')


def test_html_explicit_document_completeness_next_item_and_beforeunload(tmp_path):
    run_review_js(tmp_path, [review_fixture()], r'''
const e=boot();assert.strictEqual(e.unload().prevented,false);
assert.throws(()=>e.evaluate("record(0,0,'approved')"));e.identity();
e.evaluate("record(0,0,'approved',true)");
const active=e.evaluate('activeKey');assert.notStrictEqual(active,'0:0');
const [di,ii]=active.split(':').map(Number);
assert(!e.evaluate(`isDone(reviews[${di}].items[${ii}])`));
assert.strictEqual(e.focuses.at(-1),`item-${di}-${ii}`);
assert.strictEqual(e.scrolls.at(-1),`item-${di}-${ii}`);
assert(e.unload().prevented);
for(let i=1;i<10;i++)e.evaluate(`record(0,${i},'approved')`);
assert.strictEqual(e.evaluate('counts(reviews[0].items).done'),10);
assert.strictEqual(e.evaluate('reviews[0].status'),'pending');
e.event('change',{dataset:{confirm:'0'},checked:true});
assert.strictEqual(e.evaluate('reviews[0].status'),'pending');
assert(e.node('error').textContent.includes('누락'));
e.event('change',{dataset:{completeness:'0'},checked:true});
assert.strictEqual(e.evaluate('reviews[0].status'),'pending');
e.event('change',{dataset:{confirm:'0'},checked:true});
assert.strictEqual(e.evaluate('reviews[0].status'),'confirmed');
assert.strictEqual(e.evaluate('reviews[0].reviewer'),'가상 검수자');
assert.strictEqual(e.evaluate('reviews[0].completeness_review.checked'),true);
e.node('export').onclick();assert.strictEqual(e.unload().prevented,false);
e.event('input',{dataset:{completenessNote:'0'},value:'새로운 누락 후보 합성 메모'});
assert.strictEqual(e.evaluate('reviews[0].status'),'pending');
assert.strictEqual(e.evaluate('reviews[0].completeness_review.checked'),false);
assert.strictEqual(e.evaluate('counts(reviews[0].items).done'),10);
assert(e.unload().prevented);
''')


@pytest.mark.parametrize("field,value", [("reviewer", "다른 합성 검수자"), ("reviewed_at", "2026-12-02"),
                                         ("status", "pending"),
                                         ("completeness_review", {"checked": False, "note": "합성 누락"})])
def test_restore_bundle_rejects_conflicting_confirmed_document_state(field, value):
    current = review_fixture()
    for item in current["items"]:
        mark_review_item(item)
    current.update(status="confirmed", reviewer="가상 검수자", reviewed_at="2026-12-03",
                   completeness_review={"checked": True, "note": "공개 합성 원문 대조"})
    incoming = deepcopy(current)
    incoming[field] = value
    with pytest.raises(ValueError):
        builder.restore_bundle(review_bundle([incoming]), [current])


def test_html_same_seed_restores_reopened_completed_item_and_invalid_cache_is_preserved(tmp_path):
    review = review_fixture()
    mark_review_item(review["items"][0])
    run_review_js(tmp_path, [review], r'''
const e=boot();e.filter('all');
e.edit('correction','0:0','{새 합성 초안');
assert.strictEqual(e.evaluate('reviews[0].items[0].decision'),'pending');
const restored=boot({store:e.store});
assert.strictEqual(restored.evaluate('recoveryProtected'),false);
assert.deepStrictEqual(restored.plain('reviews'),e.plain('reviews'));
const key=restored.evaluate('storageKey');
const raw='{깨진 공개 합성 저장 JSON';const store={[key]:raw};
const broken=boot({store});
assert.strictEqual(broken.evaluate('recoveryProtected'),true);
assert.strictEqual(broken.evaluate('reviews[0].items[0].decision'),'approved');
broken.edit('note','0:1','새 합성 메모');assert.strictEqual(store[key],raw);
broken.node('recovery').onclick();
assert.strictEqual(await broken.downloads[0].blob.text(),raw);
assert.strictEqual(broken.unload().prevented,true);
''')


def test_html_confirmed_document_and_pending_completeness_import_conflicts(tmp_path):
    review = review_fixture()
    for item in review["items"]:
        mark_review_item(item)
    review.update(status="confirmed", reviewer="가상 검수자", reviewed_at="2026-12-03",
                  completeness_review={"checked": True, "note": "공개 합성 원문 대조"})
    run_review_js(tmp_path, [review], r'''
const e=boot();const before=e.plain('reviews');
for(const patch of [{reviewer:'다른 합성 검수자'},{reviewed_at:'2026-12-02'},
                   {status:'pending'},{completeness_review:{checked:true,note:'합성 변경'}}]){
  const incoming=structuredClone(before);Object.assign(incoming[0],patch);
  await e.importReviews(incoming);
  assert.deepStrictEqual(e.plain('reviews'),before);
  assert(e.node('error').textContent.includes('충돌'));
}
e.event('input',{dataset:{completenessNote:'0'},value:'아직 확인 중인 합성 누락 메모'});
const pending=e.plain('reviews'),incoming=structuredClone(pending);
incoming[0].completeness_review.note='다른 합성 누락 메모';
e.answers.push(false);await e.importReviews(incoming);
assert.deepStrictEqual(e.plain('reviews'),pending);
e.answers.push(true);await e.importReviews(incoming);
assert.deepStrictEqual((await e.downloadData()).reviews,pending);
assert.deepStrictEqual(e.plain('reviews'),incoming);
''')


def test_html_json_error_position_without_browser_position_messages(tmp_path):
    run_review_js(tmp_path, [review_fixture()], r'''
const e=boot();
// 브라우저가 위치 없는 메시지를 주는 경우를 강제하여 fallback 자체를 검증한다.
e.evaluate(`const originalJSONParse=JSON.parse;
JSON.parse=text=>{try{return originalJSONParse(text);}catch(_){throw Error('Invalid JSON');}};`);
for(const [text,position] of [
  ['{\n"a": }','2행 6열'],
  ['[1\n2]','2행 1열'],
  ['{\n"a" 1}','2행 5열'],
  ['"\\q"','1행 3열'],
  ['"\\u12x4"','1행 6열'],
  ['"a\nb"','1행 3열'],
  ['{\n"a":','2행 5열']
]){
  e.ctx.badJSON=text;
  assert(e.evaluate('draftError(badJSON)').includes(position),text+' 위치: '+e.evaluate('draftError(badJSON)'));
}
for(const text of ['null','{"a":[1,true,false,null,-1.2e+3]}','"\\u1234"']){
  e.ctx.validJSON=text;assert.strictEqual(e.evaluate('draftError(validJSON)'),null);
}
''')


def test_review_completeness_metadata_requires_boolean_and_preserves_legacy():
    expected = review_fixture()
    completed = deepcopy(expected)
    for item in completed["items"]:
        mark_review_item(item)
    completed.update(status="confirmed", reviewer="가상 검수자", reviewed_at="2026-12-03")
    # 기존 검수 기록에는 optional 필드가 없을 수 있다.
    builder.validate_review(completed, expected)
    for status in ("pending", "confirmed"):
        for malformed in (None, [], {"checked": "false"}, {"checked": []},
                          {"checked": None}, {"checked": True, "note": []}):
            incoming = deepcopy(completed)
            incoming.update(status=status, completeness_review=malformed)
            with pytest.raises(ValueError):
                builder.validate_review(incoming, expected)
    incoming = deepcopy(completed)
    incoming["completeness_review"] = {"checked": False}
    with pytest.raises(ValueError):
        builder.validate_review(incoming, expected)
    incoming["status"] = "pending"
    builder.validate_review(incoming, expected)
    incoming.update(status="confirmed", completeness_review={"checked": True, "note": "합성 누락 확인"})
    builder.validate_review(incoming, expected)


def test_html_completeness_import_types_and_new_confirmation_are_strict(tmp_path):
    review = review_fixture()
    for item in review["items"]:
        mark_review_item(item)
    run_review_js(tmp_path, [review], r'''
const e=boot();e.identity();const base=e.plain('reviews');
for(const status of ['pending','confirmed']){
  for(const malformed of [null,[],{checked:'false'},{checked:[]},{checked:null},{checked:true,note:[]}]){
    e.ctx.incoming=structuredClone(base);
    Object.assign(e.ctx.incoming[0],{status,reviewer:'가상 검수자',reviewed_at:'2026-12-03',completeness_review:malformed});
    assert.throws(()=>e.evaluate('validateImport(incoming)'));
  }
}
e.ctx.incoming=structuredClone(base);
Object.assign(e.ctx.incoming[0],{status:'confirmed',reviewer:'가상 검수자',reviewed_at:'2026-12-03'});
assert.doesNotThrow(()=>e.evaluate('validateImport(incoming)'),'optional 누락 검토 필드가 없는 기존 확정 기록은 보존');
e.ctx.incoming[0].completeness_review={checked:false};
assert.throws(()=>e.evaluate('validateImport(incoming)'));
e.ctx.incoming[0].completeness_review={checked:true,note:'합성 누락 확인'};
assert.doesNotThrow(()=>e.evaluate('validateImport(incoming)'));
e.evaluate("reviews[0].completeness_review={checked:'false'}");
e.event('change',{dataset:{confirm:'0'},checked:true});
assert.strictEqual(e.evaluate('reviews[0].status'),'pending');
assert(e.node('error').textContent.includes('누락 검토'));
''')


def proposal_fixture():
    review = review_fixture()
    for item in review["items"]:
        mark_review_item(item)
    mark_review_item(review["items"][0], "corrected")
    mark_review_item(review["items"][-1], "deferred")
    confirmed = review_fixture(document_id="SECOND-SYNTHETIC")
    for item in confirmed["items"]:
        mark_review_item(item)
    confirmed.update(status="confirmed", reviewer="가상 검수자", reviewed_at="2026-12-03")
    reviews = [review, confirmed]
    baseline = review_bundle(deepcopy(reviews))
    raw = json.dumps(baseline, ensure_ascii=False).encode()
    baseline_sha = hashlib.sha256(raw).hexdigest()
    action = next(i["original_item"] for i in review["items"] if i["field_name"] == "required_actions")
    added = deepcopy(action)
    added["item_id"] = "ACT-090"
    excluded = deepcopy(added)
    excluded["item_id"] = "ACT-091"
    before = deepcopy(review["items"][0]["corrected_item"])
    updated = deepcopy(before)
    updated["source_value"] = "공개 합성 보강 제안"
    def candidate(pid, kind, item, prior=None, recommendation=None):
        return {"proposal_id": pid, "source_candidate_ids": [pid + "-source"],
                "document_id": review["document_id"],
                "field_name": "eligibility_conditions" if kind == "update" else "required_actions",
                "kind": kind, "recommendation": recommendation or kind,
                "target_item_ids": [prior["item_id"]] if prior else [],
                "before_item": prior, "proposed_item": item,
                "reason": "공개 합성 제안 검수용 근거", "evidence_quote": item["evidence_quote"] if item else None,
                "source_location": deepcopy(action["source_location"]), "source_file": review["source_file"],
                "visual_review_required": True, "visual_review_note": "합성 원본 앱 시각 확인 대기",
                "policy_confirmed": kind == "update"}
    manifest = {"artifact_kind": "label_proposal_review_manifest", "schema_version": "1.0.0",
                "baseline_bundle_sha256": baseline_sha,
                "items": [candidate("ADD-SYNTHETIC", "add", added),
                          candidate("UPDATE-SYNTHETIC", "update", updated, before),
                          candidate("EXCLUDE-SYNTHETIC", "add", excluded, recommendation="exclude"),
                          candidate("DECISION-SYNTHETIC", "decision", None, recommendation="needs_decision")]}
    options = {"proposal_manifest": manifest, "manifest_sha256": "c" * 64,
               "baseline_bundle_sha256": baseline_sha}
    return reviews, baseline, raw, options


def test_proposal_manifest_preserves_effective_baseline_and_rejects_forged_binding():
    reviews, baseline, _, opts = proposal_fixture()
    snapshot = deepcopy(reviews)
    manifest = opts["proposal_manifest"]
    assert proposals.validate_manifest(manifest, reviews, opts["baseline_bundle_sha256"]) == manifest
    assert manifest["items"][1]["before_item"] == reviews[0]["items"][0]["corrected_item"]
    assert manifest["items"][1]["before_item"] != reviews[0]["items"][0]["original_item"]
    for damage in ("hash", "before", "collision", "schema", "target", "source", "duplicate", "dependency"):
        changed = deepcopy(manifest)
        if damage == "hash":
            changed["baseline_bundle_sha256"] = "f" * 64
        elif damage == "before":
            changed["items"][1]["before_item"] = deepcopy(reviews[0]["items"][0]["original_item"])
        elif damage == "collision":
            changed["items"][0]["proposed_item"]["item_id"] = "ACT-001"
        elif damage == "schema":
            changed["items"][1]["proposed_item"]["normalized_value"]["comparator"] = "less_than"
        elif damage == "target":
            changed["items"][1]["target_item_ids"] = ["EL-999"]
        elif damage == "source":
            changed["items"][0]["source_file"] = "https://outside.invalid/private"
        elif damage == "duplicate":
            changed["items"][1]["proposal_id"] = changed["items"][0]["proposal_id"]
        else:
            changed["items"][0]["proposed_item"]["normalized_value"]["dependency_item_ids"] = ["ACT-999"]
        with pytest.raises(Exception):
            proposals.validate_manifest(changed, reviews, opts["baseline_bundle_sha256"])
    assert reviews == snapshot == baseline["reviews"]


def test_proposal_workspace_requires_complete_human_decisions_and_full_items():
    reviews, _, _, opts = proposal_fixture()
    manifest = opts["proposal_manifest"]
    records = proposals.pending_reviews(manifest)
    workspace = {"manifest_sha256": opts["manifest_sha256"], "proposal_reviews": records}
    assert proposals.validate_workspace(workspace, manifest, opts["manifest_sha256"], reviews) == records
    record = records[0]
    record.update(decision="corrected", corrected_item=deepcopy(manifest["items"][0]["proposed_item"]),
                  reviewer="합성 검수자", reviewed_at="2026-12-11")
    assert proposals.validate_workspace(workspace, manifest, opts["manifest_sha256"], reviews) == records
    for damage in ("missing", "hash", "duplicate", "identity", "empty_payload", "schema", "dependency", "no_value"):
        changed = deepcopy(workspace)
        if damage == "missing":
            changed["proposal_reviews"].pop()
        elif damage == "hash":
            changed["manifest_sha256"] = "a" * 64
        elif damage == "duplicate":
            changed["proposal_reviews"][1] = deepcopy(changed["proposal_reviews"][0])
        elif damage == "identity":
            changed["proposal_reviews"][0]["reviewer"] = ""
        elif damage == "empty_payload":
            changed["proposal_reviews"][0]["corrected_item"] = None
        elif damage == "schema":
            changed["proposal_reviews"][0]["corrected_item"]["normalized_value"]["mandatory"] = "yes"
        elif damage == "dependency":
            changed["proposal_reviews"][0]["corrected_item"]["normalized_value"]["dependency_item_ids"] = ["ACT-999"]
        else:
            changed["proposal_reviews"][3].update(decision="approved", reviewer="합성", reviewed_at="2026-12-11")
        with pytest.raises(Exception):
            proposals.validate_workspace(changed, manifest, opts["manifest_sha256"], reviews)


def test_html_proposal_mode_decisions_preserve_baseline_and_document_confirmation(tmp_path):
    reviews, _, _, opts = proposal_fixture()
    run_review_js(tmp_path, reviews, r'''
const e=boot();const before=e.plain('initial');
assert.strictEqual(e.node('mode').value,'proposals');
assert.strictEqual(e.evaluate('proposalRows().length'),3);
assert.strictEqual(e.evaluate('proposalReviews.every(r=>r.decision==="pending")'),true);
assert.strictEqual(e.node('documents').hidden,true);
assert(e.node('proposal-cards').innerHTML.includes('현재 유효값'));
assert(e.node('proposal-cards').innerHTML.includes('확정 기준에 따른 추천'));
assert(e.node('proposal-cards').innerHTML.includes('원본 앱 시각 대조 미완료'));
assert.throws(()=>e.evaluate('recordProposal(0,"approved")'));
e.identity();e.evaluate('recordProposal(0,"approved")');
e.evaluate('recordProposal(1,"approved")');
assert.throws(()=>e.evaluate('recordProposal(3,"approved")'));
e.evaluate('recordProposal(3,"deferred")');
e.node('proposal-filter').value='excluded-recommendation';e.event('change',e.node('proposal-filter'));
assert.strictEqual(e.evaluate('proposalRows().length'),1);
assert.strictEqual(e.evaluate('proposalReviews[2].decision'),'pending');
e.evaluate('recordProposal(2,"excluded")');
assert.deepStrictEqual(e.plain('reviews'),before);
e.node('mode').value='baseline';e.event('change',e.node('mode'));
assert(e.node('confirmations').innerHTML.includes('비활성화'));
assert(e.node('cards').innerHTML.includes('<fieldset disabled>'));
assert.throws(()=>e.evaluate('record(0,0,"approved")'));
e.event('input',{dataset:{note:'0:0'},value:'원본 변경 시도'});
e.event('change',{dataset:{confirm:'0'},checked:true});
assert.deepStrictEqual(e.plain('reviews'),before);
e.node('export').onclick();const result=await e.downloadData();
assert.deepStrictEqual(result.reviews,before);
assert.strictEqual(result.proposal_review_workspace.manifest_sha256,'c'.repeat(64));
assert.deepStrictEqual(result.proposal_review_workspace.proposal_reviews.map(r=>r.decision),['approved','approved','excluded','deferred']);
assert.strictEqual(result.reviews[1].status,'confirmed');
assert.strictEqual(e.unload().prevented,false);
''', **opts)


def test_html_proposal_question_filter_includes_candidates_with_payloads(tmp_path):
    reviews, _, _, opts = proposal_fixture()
    opts["proposal_manifest"]["items"][0]["recommendation"] = "needs_decision"
    run_review_js(tmp_path, reviews, r'''
const e=boot(),before=e.plain('reviews');
e.node('proposal-filter').value='decision';e.event('change',e.node('proposal-filter'));
assert.deepStrictEqual(e.plain('proposalRows().map(x=>x.p.proposal_id)'),
                      ['ADD-SYNTHETIC','DECISION-SYNTHETIC']);
assert(e.evaluate('proposalReviews.every(r=>r.decision==="pending")'));
assert.deepStrictEqual(e.plain('reviews'),before);
''', **opts)


def test_html_proposal_json_validation_live_edit_cache_and_legacy_import(tmp_path):
    reviews, _, _, opts = proposal_fixture()
    run_review_js(tmp_path, reviews, r'''
const e=boot();e.identity();
let area=e.query('[data-proposal-correction="0"]');
area.value='{\nitem_id: }';e.event('input',{dataset:{proposalCorrection:'0'},value:area.value});
assert(e.query('[data-proposal-error="0"]').textContent.includes('JSON 문법 오류'));
assert.throws(()=>e.evaluate('recordProposal(0,"corrected")'));
const corrected=e.plain('proposalManifest.items[0].proposed_item');corrected.source_value='공개 합성 수정후 채택';
area.value=JSON.stringify({...corrected,normalized_value:{...corrected.normalized_value,mandatory:'yes'}});
e.event('input',{dataset:{proposalCorrection:'0'},value:area.value});
assert.throws(()=>e.evaluate('recordProposal(0,"corrected")'));
area.value=JSON.stringify(corrected);e.event('input',{dataset:{proposalCorrection:'0'},value:area.value});
e.evaluate('recordProposal(0,"corrected")');
assert.strictEqual(e.evaluate('proposalReviews[0].corrected_item.source_value'),'공개 합성 수정후 채택');
const before=e.plain('reviews'),work=e.plain('proposalReviews');
await e.importReviews(before);assert.deepStrictEqual(e.plain('proposalReviews'),work);
const restored=boot({store:e.store});
assert.deepStrictEqual(restored.plain('proposalReviews'),work);
assert.deepStrictEqual(restored.plain('reviews'),before);
assert.strictEqual(restored.unload().prevented,true);
restored.node('export').onclick();const clean=boot({store:restored.store});assert.strictEqual(clean.unload().prevented,false);
''', **opts)


def test_html_proposal_import_is_atomic_and_protects_completed_decisions(tmp_path):
    reviews, _, _, opts = proposal_fixture()
    run_review_js(tmp_path, reviews, r'''
const e=boot();e.identity();e.evaluate('recordProposal(0,"approved")');
const before=e.plain('reviews'),work=e.plain('proposalWorkspace()');
for(const damage of ['binding','duplicate','fullitem','conflict','baseline']){
 const incoming=structuredClone(before),workspace=structuredClone(work);
 if(damage==='binding')workspace.manifest_sha256='wrong';
 if(damage==='duplicate')workspace.proposal_reviews[1]=structuredClone(workspace.proposal_reviews[0]);
 if(damage==='fullitem')Object.assign(workspace.proposal_reviews[1],{decision:'corrected',corrected_item:{item_id:'EL-001'},reviewer:'합성',reviewed_at:'2026-12-11'});
 if(damage==='conflict')workspace.proposal_reviews[0].review_note='충돌하는 완료 메모';
 if(damage==='baseline')incoming[0].items[0].review_note='원본 변조';
 await e.importReviews(incoming,workspace);
 assert.deepStrictEqual(e.plain('reviews'),before);
 assert.deepStrictEqual(e.plain('proposalWorkspace()'),work);
}
await e.importReviews(before,work);assert.deepStrictEqual(e.plain('proposalWorkspace()'),work);
// 기존 버전 HTML은 workspace를 가진 export도 기존 기록만 복원한다.
''', **opts)


def test_html_proposal_payload_schema_matches_all_six_fields(tmp_path):
    reviews, _, _, opts = proposal_fixture()
    run_review_js(tmp_path, reviews, r'''
const e=boot();
for(const reviewItem of e.plain('initial[0].items')){
 const p={field_name:reviewItem.field_name,document_id:e.evaluate('initial[0].document_id'),proposed_item:reviewItem.original_item};
 e.ctx.sample=reviewItem.original_item;e.ctx.definition=p;
 assert.doesNotThrow(()=>e.evaluate('validateProposalItem(sample,definition)'),reviewItem.item_id);
}
e.ctx.sample=e.plain('proposalManifest.items[0].proposed_item');
e.ctx.definition=e.plain('proposalManifest.items[0]');
for(const damage of ['unknown_key','source_location','conditional','id','dependency','nonfinite']){
 e.ctx.sample=e.plain('proposalManifest.items[0].proposed_item');
 if(damage==='unknown_key')e.ctx.sample.unregistered='forged';
 if(damage==='source_location')e.ctx.sample.source_location.page='first';
 if(damage==='conditional')e.ctx.sample.normalized_value=null;
 if(damage==='id')e.ctx.sample.item_id='ACT-999';
 if(damage==='dependency')e.ctx.sample.normalized_value.dependency_item_ids=['ACT-999'];
 if(damage==='nonfinite')e.ctx.sample.source_location.page=Infinity;
 assert.throws(()=>e.evaluate('validateProposalItem(sample,definition)'),damage);
}
''', **opts)


def test_proposal_cli_regeneration_binds_original_export_without_writing_reviews(tmp_path, monkeypatch):
    reviews, baseline, raw, opts = proposal_fixture()
    # A single synthetic document is sufficient for the CLI's complete baseline check.
    reviews = reviews[:1]
    baseline["reviews"] = deepcopy(reviews)
    raw = json.dumps(baseline, ensure_ascii=False).encode()
    opts["baseline_bundle_sha256"] = hashlib.sha256(raw).hexdigest()
    opts["proposal_manifest"]["baseline_bundle_sha256"] = opts["baseline_bundle_sha256"]
    original = tmp_path / "original-bundle.json"
    original.write_bytes(raw)
    manifest_path = tmp_path / "proposals.json"
    manifest_path.write_text(json.dumps(opts["proposal_manifest"], ensure_ascii=False))
    manifest_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    export = deepcopy(baseline)
    export["proposal_review_workspace"] = {"manifest_sha256": manifest_hash,
        "proposal_reviews": proposals.pending_reviews(opts["proposal_manifest"])}
    export["proposal_review_workspace"]["proposal_reviews"][0].update(
        decision="approved", reviewer="합성 검수자", reviewed_at="2026-12-11")
    exported = tmp_path / "exported-bundle.json"
    exported.write_text(json.dumps(export, ensure_ascii=False, indent=2))
    assert hashlib.sha256(exported.read_bytes()).hexdigest() != opts["baseline_bundle_sha256"]
    monkeypatch.setattr(builder, "PRIVATE_ROOT", tmp_path)
    monkeypatch.setattr(builder, "validate_one", lambda *args: example())
    monkeypatch.setattr(builder, "parse_document", lambda *args: parsed())
    # Bind regenerated metadata to the public synthetic source/label hashes used by this fixture.
    monkeypatch.setattr(builder, "sha256", lambda path: (
        hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path) in [original, exported]
        else "b" * 64 if str(path).endswith("_answer.json") else "a" * 64))
    write_attempts = []
    def prohibit_write(*args):
        write_attempts.append(args)
        raise AssertionError("Proposal generation must never write baseline review files")
    monkeypatch.setattr(builder, "write_review", prohibit_write)
    args = ["--document-ids", reviews[0]["document_id"], "--review-bundle", str(exported),
            "--proposal-manifest", str(manifest_path), "--baseline-review-bundle", str(original)]
    assert builder.main(args) == 0
    html = (tmp_path / "review.html").read_text()
    assert '"decision": "approved"' in html
    assert original.read_bytes() == raw
    assert json.loads(exported.read_text()) == export
    assert not list(tmp_path.glob("*_review.json"))
    # Omitting the manifest must stop before touching review files or replacing existing HTML.
    original_html = (tmp_path / "review.html").read_bytes()
    assert builder.main(["--document-ids", reviews[0]["document_id"], "--review-bundle", str(exported)]) == 1
    assert (tmp_path / "review.html").read_bytes() == original_html
    assert write_attempts == []
    # A different original file or a forged export cannot silently rebind the manifest.
    assert builder.main(args[:-2]) == 1
    forged = deepcopy(export)
    forged["reviews"][0]["items"][0]["review_note"] = "baseline mutation"
    exported.write_text(json.dumps(forged))
    assert builder.main(args) == 1


def test_html_proposal_pending_import_backup_and_invalid_cache_recovery(tmp_path):
    reviews, _, _, opts = proposal_fixture()
    run_review_js(tmp_path, reviews, r'''
const e=boot();
e.event('input',{dataset:{proposalNote:'0'},value:'진행 중인 공개 합성 제안 메모'});
const original=e.plain('proposalWorkspace()'),incoming=structuredClone(original),baseline=e.plain('initial');
incoming.proposal_reviews[0].review_note='가져올 다른 공개 합성 메모';
e.answers.push(false);await e.importReviews(baseline,incoming);
assert.deepStrictEqual(e.plain('proposalWorkspace()'),original);assert.strictEqual(e.downloads.length,0);
e.answers.push(true);await e.importReviews(baseline,incoming);
assert.deepStrictEqual((await e.downloadData()).proposal_review_workspace,original);
assert.deepStrictEqual(e.plain('proposalWorkspace()'),incoming);
const key=e.evaluate('storageKey'),damaged=JSON.parse(e.store[key]);
damaged.proposal_review_workspace.manifest_sha256='unbound';
e.store[key]=JSON.stringify(damaged);const protectedRaw=e.store[key];
const restored=boot({store:e.store});assert.strictEqual(restored.evaluate('recoveryProtected'),true);
assert(restored.evaluate('proposalReviews.every(r=>r.decision==="pending"&&r.review_note==="")'));
restored.event('input',{dataset:{proposalNote:'0'},value:'복원 충돌 후 공개 합성 새 메모'});
assert.strictEqual(restored.store[key],protectedRaw);
restored.node('export').onclick();
assert.deepStrictEqual((await restored.downloadData()).reviews,baseline);
restored.node('recovery').onclick();assert.strictEqual(await restored.downloads.at(-1).blob.text(),protectedRaw);
''', **opts)


def test_proposal_datetime_uri_formats_have_python_browser_parity(tmp_path):
    from jsonschema import Draft202012Validator
    reviews, _, _, opts = proposal_fixture()
    item = deepcopy(next(i["original_item"] for i in reviews[0]["items"] if i["field_name"] == "periods"))
    item["normalized_value"].update(date_type="exact_datetime", precision="minute", timezone="Asia/Seoul")
    invalid = ["not-a-date", "2026-12-11T25:00:00+09:00", "2026-02-30T12:00:00+09:00", "2026-12-11T12:00:00", "2026-12-11T12:00:00+09:99", "2026-12-11T24:00:00Z"]
    for value in invalid:
        item["normalized_value"].update(start_iso=value, end_iso=value)
        with pytest.raises(Exception):
            proposals.validate_item(item, "periods")
    item["normalized_value"].update(start_iso="2026-12-11T12:00:00+09:00", end_iso="2026-12-11T12:00:00+09:00")
    proposals.validate_item(item, "periods")
    uri_validator = Draft202012Validator({"type": "string", "format": "uri"}, format_checker=proposals.FORMAT_CHECKER)
    for value in ["not-a-uri", "https://example.invalid/has space", "/relative/path", "https://example.invalid/%GG", "https://example.invalid/<bad>"]:
        assert list(uri_validator.iter_errors(value))
    for value in ["https://example.invalid/source.pdf", "mailto:synthetic@example.invalid"]:
        uri_validator.validate(value)
    run_review_js(tmp_path, reviews, r'''
const e=boot();e.ctx.dateItem=structuredClone(e.plain('initial[0].items.find(i=>i.field_name==="periods").original_item'));
e.evaluate('Object.assign(dateItem.normalized_value,{date_type:"exact_datetime",precision:"minute",timezone:"Asia/Seoul"})');
for(const value of ['not-a-date','2026-12-11T25:00:00+09:00','2026-02-30T12:00:00+09:00','2026-12-11T12:00:00','2026-12-11T12:00:00+09:99','2026-12-11T24:00:00Z']){
 e.ctx.invalidTime=value;e.evaluate('Object.assign(dateItem.normalized_value,{start_iso:invalidTime,end_iso:invalidTime})');
 assert.throws(()=>e.evaluate('schemaCheck([dateItem],proposalItemSchema.properties.fields.properties.periods)'));
}
e.evaluate('Object.assign(dateItem.normalized_value,{start_iso:"2026-12-11T12:00:00+09:00",end_iso:"2026-12-11T12:00:00+09:00"})');
assert.doesNotThrow(()=>e.evaluate('schemaCheck([dateItem],proposalItemSchema.properties.fields.properties.periods)'));
for(const value of ['not-a-uri','https://example.invalid/has space','/relative/path','https://example.invalid/%GG','https://example.invalid/<bad>']){
 e.ctx.uri=value;assert.throws(()=>e.evaluate('schemaCheck(uri,{type:"string",format:"uri"})'));
}
for(const value of ['https://example.invalid/source.pdf','mailto:synthetic@example.invalid']){
 e.ctx.uri=value;assert.doesNotThrow(()=>e.evaluate('schemaCheck(uri,{type:"string",format:"uri"})'));
}
''', **opts)


def test_manifest_cannot_bypass_existing_item_binding_with_decision_kind():
    reviews, _, _, opts = proposal_fixture()
    manifest = opts["proposal_manifest"]
    for damage in ("decision_existing_payload", "decision_new_payload", "decision_target_no_before", "add_target", "add_recommend_update", "update_recommend_add", "decision_recommend_update"):
        changed = deepcopy(manifest)
        if damage == "decision_existing_payload":
            changed["items"][1].update(kind="decision", recommendation="needs_decision", before_item=None, target_item_ids=[])
        elif damage == "decision_new_payload":
            changed["items"][0].update(kind="decision", recommendation="needs_decision")
        elif damage == "decision_target_no_before":
            changed["items"][3]["target_item_ids"] = [reviews[0]["items"][0]["item_id"]]
        elif damage == "add_target":
            changed["items"][0]["target_item_ids"] = [reviews[0]["items"][0]["item_id"]]
        elif damage == "add_recommend_update":
            changed["items"][0]["recommendation"] = "update"
        elif damage == "update_recommend_add":
            changed["items"][1]["recommendation"] = "add"
        else:
            changed["items"][3]["recommendation"] = "update"
        with pytest.raises(ValueError):
            proposals.validate_manifest(changed, reviews, opts["baseline_bundle_sha256"])
    # A decision with an exact baseline target permits explicit manual correction of that ID.
    changed = deepcopy(manifest)
    decision = changed["items"][3]
    decision.update(field_name="eligibility_conditions", before_item=deepcopy(manifest["items"][1]["before_item"]),
                    target_item_ids=deepcopy(manifest["items"][1]["target_item_ids"]))
    proposals.validate_manifest(changed, reviews, opts["baseline_bundle_sha256"])
    records = proposals.pending_reviews(changed)
    records[3].update(decision="corrected", corrected_item=deepcopy(decision["before_item"]),
                      reviewer="합성 검수자", reviewed_at="2026-12-11")
    workspace = {"manifest_sha256": opts["manifest_sha256"], "proposal_reviews": records}
    proposals.validate_workspace(workspace, changed, opts["manifest_sha256"], reviews)
    records[3]["corrected_item"]["item_id"] = "EL-999"
    with pytest.raises(ValueError):
        proposals.validate_workspace(workspace, changed, opts["manifest_sha256"], reviews)


def test_html_proposal_focus_guard_preserves_dirty_editor_and_return_focus(tmp_path):
    reviews, _, _, opts = proposal_fixture()
    run_review_js(tmp_path, reviews, r'''
const e=boot();
e.event('focusin',{closest:()=>({id:'proposal-0'})});
e.event('input',{dataset:{proposalCorrection:'0'},value:'{진행 중인 공개 합성 초안'});
const before=e.node('proposal-cards').innerHTML;
assert.strictEqual(e.evaluate('activeKey'),'proposal:0');
e.answers.push(false);e.event('focusin',{closest:()=>({id:'proposal-1'})});
assert.strictEqual(e.evaluate('activeKey'),'proposal:0');
assert.strictEqual(e.focuses.at(-1),'proposal-0');
assert(e.confirmations.at(-1).includes('초안'));
assert.strictEqual(e.node('proposal-cards').innerHTML,before);
assert.strictEqual(e.evaluate('proposalReviews[0].correction_draft'),'{진행 중인 공개 합성 초안');
e.answers.push(true);e.event('focusin',{closest:()=>({id:'proposal-1'})});
assert.strictEqual(e.evaluate('activeKey'),'proposal:1');
assert(e.evaluate('dirtyDrafts.has("proposal:0")'));
assert.deepStrictEqual(e.plain('reviews'),e.plain('initial'));
''', **opts)


def test_proposal_additional_evidence_is_separate_escaped_and_validated(tmp_path):
    reviews, _, _, opts = proposal_fixture()
    manifest = opts["proposal_manifest"]
    core = manifest["items"][0]["evidence_quote"]
    manifest["items"][0]["evidence_sources"] = [
        {"evidence_quote": "별도의 공개 합성 조건 근거", "source_location": {"paragraph_index": 4},
         "reason": "코어 인용과 다른 위치의 조건 보강"},
        {"evidence_quote": '</script><img src="outside" onerror="synthetic">',
         "source_location": {"section": "합성 참고"}}]
    proposals.validate_manifest(manifest, reviews, opts["baseline_bundle_sha256"])
    assert manifest["items"][0]["evidence_quote"] == core
    for malformed in (None, {}, [None], [{"evidence_quote": 1, "source_location": {}}],
                      [{"evidence_quote": "합성", "source_location": None}],
                      [{"evidence_quote": "합성", "source_location": {}, "reason": []}]):
        changed = deepcopy(manifest)
        changed["items"][0]["evidence_sources"] = malformed
        with pytest.raises(ValueError):
            proposals.validate_manifest(changed, reviews, opts["baseline_bundle_sha256"])
    run_review_js(tmp_path, reviews, r'''
const e=boot(),cards=e.node('proposal-cards').innerHTML;
assert(cards.includes('추가 근거 1'));assert(cards.includes('추가 근거 2'));
assert(cards.includes('별도의 공개 합성 조건 근거'));
assert(cards.includes('코어 인용과 다른 위치의 조건 보강'));
assert(cards.includes('&lt;/script&gt;&lt;img'));
assert(!cards.includes('<img'));
assert(e.evaluate('proposalManifest.items[0].evidence_quote')!=='별도의 공개 합성 조건 근거');
assert.deepStrictEqual(e.plain('reviews'),e.plain('initial'));
''', **opts)



def test_html_proposal_progress_separates_active_exclusion_and_immutable_baseline(tmp_path):
    reviews, _, _, opts = proposal_fixture()
    opts["proposal_manifest"]["items"][1]["visual_review_required"] = False
    run_review_js(tmp_path, reviews, r'''
const e=boot();
assert(e.node('progress').textContent.includes('기본 검수 0/3'));
assert(e.node('progress').textContent.includes('제외 추천 0/1'));
assert(e.node('progress').textContent.includes('전체 4 / 표시 3 / 숨김 1'));
assert(e.node('summary').innerHTML.includes('미검수 4'));
assert(e.node('summary').innerHTML.includes('기존 기록 20: 승인 18 · 수정 1 · 보류 1'));
assert(e.node('proposal-cards').innerHTML.includes('정책 추천: 추가'));
assert(e.node('proposal-cards').innerHTML.includes('실제 판정: <span data-proposal-state="0">미검수'));
assert(e.evaluate('proposalReviews.every(r=>r.decision==="pending")'));
function filter(value){e.node('proposal-filter').value=value;e.event('change',e.node('proposal-filter'));}
for(const [value,size]of [['add',1],['update',1],['decision',1],['visual',2],['excluded-recommendation',1],['all',4]]){
 filter(value);assert.strictEqual(e.evaluate('proposalRows().length'),size,value);
 assert(e.node('progress').textContent.includes(`전체 4 / 표시 ${size} / 숨김 ${4-size}`));
}
e.identity();e.evaluate('recordProposal(0,"approved")');e.evaluate('recordProposal(2,"excluded")');e.evaluate('recordProposal(3,"deferred")');
assert(e.node('progress').textContent.includes('기본 검수 1/3'));
assert(e.node('progress').textContent.includes('제외 추천 1/1'));
assert(e.node('summary').innerHTML.includes('제안 판정: 미검수 1 · 승인 1 · 수정 후 채택 0 · 제외 1 · 보류 1'));
filter('pending');assert.strictEqual(e.evaluate('proposalRows().length'),2);
filter('add');assert.strictEqual(e.evaluate('proposalRows().length'),0);
filter('update');assert.strictEqual(e.evaluate('proposalRows().length'),1);
filter('decision');assert.strictEqual(e.evaluate('proposalRows().length'),1);
filter('done');assert.strictEqual(e.evaluate('proposalRows().length'),2);
// Editing reopens one completed card but keeps the current DOM and caret intact.
const before=e.node('proposal-cards').innerHTML;
e.event('input',{dataset:{proposalCorrection:'0'},value:'{새 공개 합성 초안'});
assert.strictEqual(e.node('proposal-cards').innerHTML,before);
assert.strictEqual(e.evaluate('proposalRows().length'),1);
assert(e.node('progress').textContent.includes('전체 4 / 표시 2 / 숨김 2'));
assert(e.node('progress').textContent.includes('기본 검수 0/3'));
assert(e.node('summary').innerHTML.includes('기존 기록 20: 승인 18 · 수정 1 · 보류 1'));
assert.deepStrictEqual(e.plain('reviews'),e.plain('initial'));
''', **opts)
