"""Separate proposal review workspace; never apply proposals to baseline labels."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import re

from jsonschema import Draft202012Validator, FormatChecker

SCHEMA_PATH = Path(__file__).parent / "schemas/answer_key.schema.json"
ITEM_SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
FIELDS = tuple(ITEM_SCHEMA["properties"]["fields"]["properties"])
DECISIONS = {"pending", "approved", "corrected", "excluded", "deferred"}

FORMAT_CHECKER = FormatChecker()


@FORMAT_CHECKER.checks("date-time")
def valid_datetime_format(value: object) -> bool:
    if not isinstance(value, str):
        return True
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value):
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


@FORMAT_CHECKER.checks("uri")
def valid_uri_format(value: object) -> bool:
    if not isinstance(value, str):
        return True
    return bool(re.fullmatch(r"[a-z][a-z0-9+.-]*:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*", value, re.I)
                and not re.search(r"%(?![0-9a-f]{2})", value, re.I))


def valid_date(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
        except ValueError:
            return False


def validate_item(item: dict, field: str) -> None:
    if field not in FIELDS:
        raise ValueError("Unknown proposal field")
    json.dumps(item, allow_nan=False)
    schema = {**ITEM_SCHEMA, "$ref": "#/properties/fields/properties/" + field}
    for key in ("type", "required", "additionalProperties"):
        schema.pop(key, None)
    Draft202012Validator(schema, format_checker=FORMAT_CHECKER).validate([item])


def pending_reviews(manifest: dict) -> list[dict]:
    return [{"proposal_id": p["proposal_id"], "decision": "pending", "corrected_item": None,
             "review_note": "", "reviewer": "", "reviewed_at": None} for p in manifest["items"]]


def validate_manifest(manifest: dict, reviews: list[dict], baseline_sha256: str) -> dict:
    """Bind to the exact review export and its effective corrected values."""
    if (not isinstance(manifest, dict)
            or manifest.get("artifact_kind") != "label_proposal_review_manifest"
            or manifest.get("schema_version") != "1.0.0"
            or not re.fullmatch(r"[0-9a-f]{64}", baseline_sha256 or "")
            or manifest.get("baseline_bundle_sha256") != baseline_sha256):
        raise ValueError("Proposal manifest baseline binding mismatch")
    items = manifest.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("Proposal manifest has no items")
    docs = {d["document_id"]: d for d in reviews}
    seen = set()
    added = set()
    for p in items:
        if not isinstance(p, dict) or not isinstance(p.get("proposal_id"), str) or not p["proposal_id"] or p["proposal_id"] in seen:
            raise ValueError("Duplicate or invalid proposal ID")
        required = {"source_candidate_ids", "document_id", "field_name", "kind", "recommendation",
                    "target_item_ids", "before_item", "proposed_item", "reason", "evidence_quote",
                    "source_location", "source_file", "visual_review_required", "visual_review_note", "policy_confirmed"}
        if not required <= p.keys():
            raise ValueError("Incomplete proposal manifest item")
        seen.add(p["proposal_id"])
        if p.get("document_id") not in docs or p.get("field_name") not in FIELDS:
            raise ValueError("Unknown proposal document/field")
        doc = docs[p["document_id"]]
        old = {i["item_id"]: i for i in doc["items"]}
        if p.get("kind") not in {"add", "update", "decision"} or p.get("recommendation") not in {"add", "update", "exclude", "needs_decision"}:
            raise ValueError("Invalid proposal kind/recommendation")
        recommendations = {"add": {"add", "needs_decision", "exclude"},
                           "update": {"update", "needs_decision"},
                           "decision": {"needs_decision", "exclude"}}
        if p["recommendation"] not in recommendations[p["kind"]]:
            raise ValueError("Proposal kind and recommendation conflict")
        for key in ("source_candidate_ids", "target_item_ids"):
            if not isinstance(p.get(key), list) or any(not isinstance(x, str) or not x for x in p[key]) or len(p[key]) != len(set(p[key])):
                raise ValueError("Invalid proposal reference IDs")
        if any(i not in old for i in p["target_item_ids"]):
            raise ValueError("Unknown proposal target")
        if p.get("source_file") != doc["source_file"]:
            raise ValueError("Proposal source file differs from baseline")
        for key in ("reason", "visual_review_note"):
            if not isinstance(p.get(key), str):
                raise ValueError("Invalid proposal explanation")
        if type(p.get("visual_review_required")) is not bool or type(p.get("policy_confirmed")) is not bool:
            raise ValueError("Invalid proposal review flags")
        if not isinstance(p.get("evidence_quote"), (str, type(None))) or not isinstance(p.get("source_location"), dict):
            raise ValueError("Invalid proposal source evidence")
        evidence_sources = p.get("evidence_sources", [])
        if not isinstance(evidence_sources, list):
            raise ValueError("Additional evidence must be a list")
        for evidence in evidence_sources:
            if (not isinstance(evidence, dict) or not isinstance(evidence.get("evidence_quote"), str)
                    or not isinstance(evidence.get("source_location"), dict)
                    or ("reason" in evidence and not isinstance(evidence["reason"], str))):
                raise ValueError("Invalid additional proposal evidence")
        related = p.get("related_existing_item_ids", [])
        if not isinstance(related, list) or any(not isinstance(ref, str) or ref not in old for ref in related):
            raise ValueError("Unknown related existing item")
        Draft202012Validator({"$ref": "#/$defs/source_location", "$defs": ITEM_SCHEMA["$defs"]}).validate(p["source_location"])
        before = p.get("before_item")
        proposed = p.get("proposed_item")
        if before is not None:
            target = old.get(before.get("item_id")) if isinstance(before, dict) else None
            effective = (target["corrected_item"] if target["decision"] == "corrected" else target["original_item"]) if target else None
            if not target or target["item_id"] not in p["target_item_ids"] or before != effective:
                raise ValueError("Proposal before value is not effective baseline")
        if p["kind"] == "update":
            if before is None or len(p["target_item_ids"]) != 1 or old[p["target_item_ids"][0]]["field_name"] != p["field_name"]:
                raise ValueError("Update needs one matching baseline item")
        if p["kind"] == "add" and (before is not None or p["target_item_ids"]):
            raise ValueError("New item cannot target or replace a baseline item")
        if p["kind"] == "decision":
            if proposed is not None:
                raise ValueError("Decision-only proposal cannot contain an item payload")
            if before is None and p["target_item_ids"]:
                raise ValueError("Decision target needs the exact effective before item")
            if before is not None and (len(p["target_item_ids"]) != 1
                    or old[p["target_item_ids"][0]]["field_name"] != p["field_name"]):
                raise ValueError("Decision editor needs one matching baseline target")
        if proposed is not None:
            validate_item(proposed, p["field_name"])
            if proposed["item_id"] in old and p["kind"] != "update":
                raise ValueError("Existing item payload must use an explicit update")
            if p["kind"] == "update" and proposed["item_id"] != before["item_id"]:
                raise ValueError("Update item ID mismatch")
            if p["kind"] == "add":
                key = (p["document_id"], proposed["item_id"])
                if proposed["item_id"] in old or key in added:
                    raise ValueError("New proposal item ID collision")
                added.add(key)
        elif p["kind"] in {"add", "update"} and p["recommendation"] in {"add", "update"}:
            raise ValueError("Adoption recommendation needs a full item")
    for p in items:
        item = p.get("proposed_item")
        if item and isinstance(item.get("normalized_value"), dict):
            known = {i["item_id"] for i in docs[p["document_id"]]["items"]}
            known.update(q["proposed_item"]["item_id"] for q in items
                         if q["document_id"] == p["document_id"] and q.get("proposed_item"))
            if any(ref not in known for ref in item["normalized_value"].get("dependency_item_ids", [])):
                raise ValueError("Unknown proposed dependency item")
    return deepcopy(manifest)


def validate_workspace(workspace: dict, manifest: dict, manifest_sha256: str,
                       baseline_reviews: list[dict] | None = None) -> list[dict]:
    if not isinstance(workspace, dict) or workspace.get("manifest_sha256") != manifest_sha256:
        raise ValueError("Proposal workspace manifest binding mismatch")
    records = workspace.get("proposal_reviews")
    expected = {p["proposal_id"]: p for p in manifest["items"]}
    if not isinstance(records, list) or len(records) != len(expected):
        raise ValueError("Proposal review count mismatch")
    seen = set()
    for record in records:
        if not isinstance(record, dict) or record.get("proposal_id") not in expected or record["proposal_id"] in seen:
            raise ValueError("Unknown or duplicate proposal review ID")
        seen.add(record["proposal_id"])
        p = expected[record["proposal_id"]]
        if not {"proposal_id", "decision", "corrected_item", "review_note", "reviewer", "reviewed_at"} <= record.keys():
            raise ValueError("Incomplete proposal review")
        if record.get("decision") not in DECISIONS:
            raise ValueError("Invalid proposal decision")
        if not isinstance(record.get("review_note"), str) or not isinstance(record.get("reviewer"), str):
            raise ValueError("Invalid proposal review text")
        if "correction_draft" in record and not isinstance(record["correction_draft"], str):
            raise ValueError("Invalid proposal draft")
        if record["decision"] != "pending" and (not record["reviewer"].strip() or not valid_date(record.get("reviewed_at"))):
            raise ValueError("Proposal reviewer/date required")
        correction = record.get("corrected_item")
        if record["decision"] == "corrected":
            validate_item(correction, p["field_name"])
            expected_id = (p.get("proposed_item") or p.get("before_item") or {}).get("item_id")
            if baseline_reviews is not None and isinstance(correction.get("normalized_value"), dict):
                known = {i["item_id"] for d in baseline_reviews if d["document_id"] == p["document_id"] for i in d["items"]}
                known.update(q["proposed_item"]["item_id"] for q in manifest["items"]
                             if q["document_id"] == p["document_id"] and q.get("proposed_item"))
                if any(ref not in known for ref in correction["normalized_value"].get("dependency_item_ids", [])):
                    raise ValueError("Unknown corrected dependency item")
            if correction["item_id"] != expected_id:
                raise ValueError("Proposal correction ID mismatch")
        elif correction is not None:
            raise ValueError("Unexpected proposal corrected payload")
        if record["decision"] == "approved":
            if p.get("proposed_item") is None:
                raise ValueError("Proposal has no value to approve")
            validate_item(p["proposed_item"], p["field_name"])
    return deepcopy(records)


def load_manifest(path: Path | str, reviews: list[dict], baseline_sha256: str) -> tuple[dict, str]:
    raw = Path(path).read_bytes()
    def reject_constant(value):
        raise ValueError("Non-finite JSON constant")
    manifest = validate_manifest(json.loads(raw, parse_constant=reject_constant), reviews, baseline_sha256)
    return manifest, hashlib.sha256(raw).hexdigest()


PROPOSAL_JS = r'''
// This workspace records decisions only; it never applies label patches.
function schemaCheck(value,schema,path='$'){
  if(schema===true)return new Set();if(schema===false)throw Error(path+': 허용하지 않는 값');
  if(schema.$ref){const ref=schema.$ref;if(!ref.startsWith('#/'))throw Error('외부 Schema 참조 불가');schema=ref.slice(2).split('/').reduce((x,k)=>x[k],proposalItemSchema);}
  const fail=message=>{throw Error(path+': '+message);},evaluated=new Set();
  const check=(v,s,p=path)=>schemaCheck(v,s,p);
  const matches=s=>{try{check(value,s);return true;}catch(_){return false;}};
  if(schema.allOf)for(const s of schema.allOf)for(const k of check(value,s))evaluated.add(k);
  for(const key of ['anyOf','oneOf'])if(schema[key]){const good=schema[key].filter(matches);if(key==='anyOf'?!good.length:good.length!==1)fail(key+' 조건 불일치');for(const s of good)for(const k of check(value,s))evaluated.add(k);}
  if(schema.not&&matches(schema.not))fail('금지된 값');
  if(schema.if){const branch=matches(schema.if)?schema.then:schema.else;if(branch)for(const k of check(value,branch))evaluated.add(k);}
  if('const'in schema&&!same(value,schema.const))fail('고정값 불일치');
  if(schema.enum&&!schema.enum.some(x=>same(x,value)))fail('허용 값 목록 불일치');
  if(schema.type){const types=Array.isArray(schema.type)?schema.type:[schema.type];if(!types.some(t=>t==='null'?value===null:t==='object'?value!==null&&typeof value==='object'&&!Array.isArray(value):t==='array'?Array.isArray(value):t==='integer'?Number.isInteger(value):t==='number'?typeof value==='number'&&Number.isFinite(value):typeof value===t))fail('자료형 불일치');}
  if(typeof value==='number'){
    if(!Number.isFinite(value))fail('유한 숫자 필요');
    if('minimum'in schema&&value<schema.minimum||'maximum'in schema&&value>schema.maximum||'exclusiveMinimum'in schema&&value<=schema.exclusiveMinimum)fail('숫자 범위 불일치');
  }
  if(typeof value==='string'){
    if(schema.minLength&&[...value].length<schema.minLength)fail('빈 문자열 불가');
    if(schema.pattern&&!new RegExp(schema.pattern).test(value))fail('문자 형식 불일치');
    if(schema.format==='date'&&(!/^\d{4}-\d{2}-\d{2}$/.test(value)||!validDate(value)))fail('날짜 형식 불일치');
    if(schema.format==='date-time'&&(!validDate(value.slice(0,10))||!/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.test(value)||!validDate(value)))fail('날짜·시각 형식 불일치');
    if(schema.format==='uri'&&(!/^[a-z][a-z0-9+.-]*:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*$/i.test(value)||/%(?![0-9a-f]{2})/i.test(value)))fail('URI 형식 불일치');
  }
  if(Array.isArray(value)){
    if(schema.minItems&&value.length<schema.minItems||schema.maxItems!==undefined&&value.length>schema.maxItems)fail('항목 수 불일치');
    if(schema.uniqueItems&&new Set(value.map(v=>JSON.stringify(v))).size!==value.length)fail('중복 항목');
    if(schema.items)value.forEach((v,i)=>check(v,schema.items,path+'['+i+']'));
  }else if(value!==null&&typeof value==='object'){
    for(const k of schema.required||[])if(!(k in value))fail(k+' 필수');
    for(const [k,s]of Object.entries(schema.properties||{}))if(k in value){check(value[k],s,path+'.'+k);evaluated.add(k);}
    if(schema.additionalProperties===false)for(const k of Object.keys(value))if(!(k in(schema.properties||{})))fail(k+' 추가 키 불가');
    if(schema.unevaluatedProperties===false)for(const k of Object.keys(value))if(!evaluated.has(k))fail(k+' 추가 키 불가');
  }
  return evaluated;
}
function validateProposalItem(item,p){
  schemaCheck([item],proposalItemSchema.properties.fields.properties[p.field_name]);
  const expected=(p.proposed_item||p.before_item)?.item_id;
  if(!expected||item.item_id!==expected)throw Error('제안 항목 ID를 유지하세요.');
  const doc=initial.find(d=>d.document_id===p.document_id),known=new Set([...doc.items.map(i=>i.item_id),...proposalManifest.items.filter(x=>x.document_id===p.document_id&&x.proposed_item).map(x=>x.proposed_item.item_id)]);
  for(const id of item.normalized_value?.dependency_item_ids||[])if(!known.has(id))throw Error('등록되지 않은 의존 항목: '+id);
}
function proposalWorkspace(){return {manifest_sha256:proposalManifestSha,proposal_reviews:proposalReviews};}
function proposalIsDone(r){return ['approved','corrected','excluded'].includes(r.decision);}
function validateProposalWorkspace(workspace){
  if(!proposalManifest||!workspace||workspace.manifest_sha256!==proposalManifestSha)throw Error('제안 manifest 연결 해시 불일치');
  const records=workspace.proposal_reviews;
  if(!Array.isArray(records)||records.length!==proposalManifest.items.length||new Set(records.map(r=>r?.proposal_id)).size!==records.length)throw Error('제안 검수 항목 수/중복 ID 오류');
  for(const r of records){
    const p=proposalManifest.items.find(p=>p.proposal_id===r.proposal_id);if(!p)throw Error('등록되지 않은 제안 ID');
    if(!['proposal_id','decision','corrected_item','review_note','reviewer','reviewed_at'].every(k=>Object.hasOwn(r,k)))throw Error('제안 판정 필수 키 누락');
    if(!['pending','approved','corrected','excluded','deferred'].includes(r.decision))throw Error('지원하지 않는 제안 판정');
    if(typeof r.review_note!=='string'||typeof r.reviewer!=='string'||('correction_draft'in r&&typeof r.correction_draft!=='string'))throw Error('제안 메모/초안 형식 오류');
    if(r.decision!=='pending'&&(!r.reviewer.trim()||!validDate(r.reviewed_at)))throw Error('제안 검수자·유효한 검수일 필요');
    if(r.decision==='corrected')validateProposalItem(r.corrected_item,p);
    else if(r.corrected_item!==null)throw Error('수정 판정과 수정값 불일치');
    if(r.decision==='approved'){if(!p.proposed_item)throw Error('승인할 제안값이 없습니다.');validateProposalItem(p.proposed_item,p);}
  }
  return structuredClone(records);
}
function mergeProposalWorkspace(workspace){
  if(workspace===undefined)return structuredClone(proposalReviews);
  const next=validateProposalWorkspace(workspace);
  for(const current of proposalReviews){const incoming=next.find(r=>r.proposal_id===current.proposal_id);if(proposalIsDone(current)&&!same(current,incoming))throw Error(current.proposal_id+': 기존 완료 제안 판정과 충돌합니다.');}
  return next;
}
function proposalPendingConflict(next){return proposalReviews.some(r=>!proposalIsDone(r)&&(r.decision!=='pending'||r.review_note||r.correction_draft)&&!same(r,next.find(x=>x.proposal_id===r.proposal_id)));}
let lastProposalShown=[];
const proposalDecisionLabels={pending:'미검수',approved:'제안 승인',corrected:'수정 후 채택',excluded:'제외',deferred:'판단 보류'};
const proposalRecommendationLabels={add:'추가',update:'기존 수정·보강',exclude:'제외 추천',needs_decision:'추가 판단'};
function proposalRows(){return proposalManifest.items.map((p,index)=>({p,r:proposalReviews.find(r=>r.proposal_id===p.proposal_id),index})).filter(({p,r})=>{
  if($('document').value&&p.document_id!==$('document').value)return false;
  const f=$('proposal-filter').value,active=!proposalIsDone(r)&&p.recommendation!=='exclude';
  return f==='all'||f==='pending'&&active||f==='excluded-recommendation'&&p.recommendation==='exclude'||f==='done'&&proposalIsDone(r)||f==='deferred'&&r.decision==='deferred'||['add','update'].includes(f)&&active&&p.kind===f||f==='decision'&&active&&p.recommendation==='needs_decision'||f==='visual'&&active&&p.visual_review_required;
});}
function proposalCounts(records){const c={total:records.length,pending:0,approved:0,corrected:0,excluded:0,deferred:0};for(const r of records)c[r.decision]++;c.done=c.approved+c.corrected+c.excluded;return c;}
function proposalProgressState(){
  const active=[],recommendedExcluded=[];
  for(const p of proposalManifest.items)(p.recommendation==='exclude'?recommendedExcluded:active).push(proposalReviews.find(r=>r.proposal_id===p.proposal_id));
  return {active:proposalCounts(active),recommendedExcluded:proposalCounts(recommendedExcluded),all:proposalCounts(proposalReviews),shown:lastProposalShown.length};
}
function refreshProposalProgress(){
  const {active:a,recommendedExcluded:x,all:c,shown}=proposalProgressState(),baseline=counts(initial.flatMap(d=>d.items));
  $('summary').innerHTML=`<span>기본 검수 (제외 추천 외) · 완료 ${a.done}/${a.total} · 미결 ${a.total-a.done}</span><span>제외 추천 · 완료 ${x.done}/${x.total} · 미결 ${x.total-x.done} · 자동 제외 아님</span><span>전체 제안 ${c.total} · 현재 표시 ${shown} · 숨김 ${c.total-shown}</span><span>제안 판정: 미검수 ${c.pending} · 승인 ${c.approved} · 수정 후 채택 ${c.corrected} · 제외 ${c.excluded} · 보류 ${c.deferred}</span><span>기존 기록 ${baseline.total}: 승인 ${baseline.approved} · 수정 ${baseline.corrected} · 보류 ${baseline.deferred} · 미검수 ${baseline.pending} · 문서 확정 ${initial.filter(d=>d.status==='confirmed').length}/${initial.length} · 모두 보존</span>`;
  $('progress').textContent=`기본 검수 ${a.done}/${a.total} · 제외 추천 ${x.done}/${x.total} · 전체 ${c.total} / 표시 ${shown} / 숨김 ${c.total-shown}`;
}
function renderProposals(){
  const shown=proposalRows();lastProposalShown=shown.map(x=>x.index);refreshProposalProgress();
  $('proposal-cards').innerHTML=shown.map(({p,r,index})=>{
    const src='../../'+p.source_file.replace(/^evaluation\//,''),loc=p.source_location||{},page=loc.page;
    return `<article tabindex="-1" class="card" id="proposal-${index}"><div class="head"><h2>${esc(p.document_id)} · ${esc(p.proposal_id)} · ${esc(fieldLabels[p.field_name])}</h2><span class="badge">정책 추천: ${esc(proposalRecommendationLabels[p.recommendation])} · 실제 판정: <span data-proposal-state="${index}">${esc(proposalDecisionLabels[r.decision])}</span></span></div><div class="body"><div class="wide"><p>${esc(p.reason)}</p><p class="warn">${p.recommendation==='needs_decision'?'추가 판단 필요 · 자동 승인되지 않음':p.policy_confirmed?'지정 정정 방향 확인됨 · 개별 제안 승인은 별도':'확정 기준에 따른 추천 · 개별 원문 검수 전'}${p.visual_review_required?' · 원본 앱 시각 대조 미완료: '+esc(p.visual_review_note):''}</p><a href="${esc(src+(page?'#page='+page:''))}" target="_blank" rel="noopener">원본 열기${page?' · '+page+'쪽':''}</a><blockquote>${esc(p.evidence_quote||'직접 인용 없음 · 원본 확인 필요')}</blockquote><pre>${esc(JSON.stringify(loc,null,2))}</pre>${(p.evidence_sources||[]).map((e,n)=>`<section class="proposal-evidence"><h3>추가 근거 ${n+1}</h3>${e.reason?`<p>${esc(e.reason)}</p>`:''}<blockquote>${esc(e.evidence_quote)}</blockquote><pre>${esc(JSON.stringify(e.source_location,null,2))}</pre></section>`).join('')}</div><div><h3>현재 유효값 · 기존 수정값 포함</h3><pre>${esc(JSON.stringify(p.before_item,null,2))}</pre></div><div><h3>제안값 · 아직 반영되지 않음</h3><pre>${esc(JSON.stringify(p.proposed_item,null,2))}</pre></div><div class="wide"><p class="muted" data-proposal-meta="${index}">검수자 ${esc(r.reviewer||'미입력')} · ${esc(r.reviewed_at||'미입력')}</p><div class="decision"><button data-proposal-approve="${index}" ${!p.proposed_item?'disabled':''}>${p.kind==='update'?'수정 제안 승인':'추가 제안 승인'}</button><button data-proposal-correct="${index}" ${!(p.proposed_item||p.before_item)?'disabled':''}>수정 후 채택</button><button class="secondary" data-proposal-exclude="${index}">이 제안 제외</button><button class="secondary" data-proposal-defer="${index}">판단 보류</button></div><label>제안 검수 메모</label><textarea data-proposal-note="${index}">${esc(r.review_note)}</textarea><details ${r.correction_draft||r.decision==='corrected'?'open':''}><summary>제안 전체 item JSON 편집 · 기존 기록에는 반영되지 않음</summary><textarea style="min-height:260px" data-proposal-correction="${index}">${esc(r.correction_draft??JSON.stringify(r.corrected_item||p.proposed_item||p.before_item,null,2))}</textarea><p data-proposal-error="${index}" class="muted">${esc(proposalDraftError(r,p)||'입력값 확인 후 수정 후 채택을 선택하세요.')}</p></details></div></div></article>`;
  }).join('');
}
function proposalDraftError(r,p){if(typeof r.correction_draft!=='string')return null;const syntax=draftError(r.correction_draft);if(syntax)return syntax;try{validateProposalItem(JSON.parse(r.correction_draft),p);return null;}catch(error){return error.message;}}
function recordProposal(index,decision){
  const p=proposalManifest.items[index];if(!p)throw Error('알 수 없는 제안');
  const current=proposalReviews.find(r=>r.proposal_id===p.proposal_id);
  if(!$('reviewer').value.trim()||!validDate($('date').value))throw Error('검수자와 유효한 검수일을 먼저 입력하세요.');
  const next={...current,decision,corrected_item:null,reviewer:$('reviewer').value.trim(),reviewed_at:$('date').value};
  if(decision==='approved'){
    if(!p.proposed_item)throw Error('승인할 제안값이 없습니다.');validateProposalItem(p.proposed_item,p);
    if(current.correction_draft&&!window.confirm('편집 초안 대신 처음 제안값을 승인할까요? 초안은 보존됩니다.'))return;
  }else if(decision==='corrected'){
    const area=document.querySelector(`[data-proposal-correction="${index}"]`),text=area?area.value:current.correction_draft;
    const error=draftError(text);if(error)throw Error(error);next.corrected_item=JSON.parse(text);validateProposalItem(next.corrected_item,p);
  }
  validateProposalWorkspace({manifest_sha256:proposalManifestSha,proposal_reviews:proposalReviews.map(r=>r.proposal_id===p.proposal_id?next:r)});
  if(proposalIsDone(current)&&!same(current,next)&&!window.confirm('기존 완료 제안 판정을 변경할까요? 기존 라벨 기록은 유지됩니다.'))return;
  proposalReviews=proposalReviews.map(r=>r.proposal_id===p.proposal_id?next:r);dirtyDrafts.delete('proposal:'+index);save();render();
}
function updateProposalDraft(index,kind,value){
  const p=proposalManifest.items[index],r=proposalReviews.find(r=>r.proposal_id===p.proposal_id);
  if(kind==='correction'){if(r.corrected_item)r.correction_draft=JSON.stringify(r.corrected_item,null,2);r.correction_draft=value;r.corrected_item=null;r.decision='pending';r.reviewer='';r.reviewed_at=null;dirtyDrafts.add('proposal:'+index);}
  else r.review_note=value;
  save();refreshProposalProgress();const error=document.querySelector(`[data-proposal-error="${index}"]`);if(error){error.textContent=proposalDraftError(r,p)||'JSON·Schema 검사 통과 · 의미는 원문 대조 필요';error.className=proposalDraftError(r,p)?'invalid':'muted';}
  const state=document.querySelector(`[data-proposal-state="${index}"]`);if(state)state.textContent=proposalDecisionLabels[r.decision];
  const meta=document.querySelector(`[data-proposal-meta="${index}"]`);if(meta)meta.textContent=`검수자 ${r.reviewer||'미입력'} · ${r.reviewed_at||'미입력'}`;
}
'''
