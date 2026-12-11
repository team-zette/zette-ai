"""기존 정답을 변경하지 않고 비공개 사람 검수 JSON·오프라인 HTML을 만든다."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
import csv
from difflib import SequenceMatcher
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import sys
import unicodedata

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from jsonschema import Draft202012Validator, FormatChecker
from parser.document_parser import parse_document
from preprocessing import build_common_document
from evaluation.validators.validate_dataset import SCHEMA, sha256, validate_one
from evaluation.label_proposals import (ITEM_SCHEMA, PROPOSAL_JS, load_manifest, pending_reviews,
                                        validate_manifest, validate_workspace)
from evaluation.validators.validate_preprocessing import audit_label_evidence, compare_parsed


PRIVATE_ROOT = ROOT / "evaluation/labels/ground_truth"
LEGACY_IDS = tuple(f"{prefix}{number:02d}" for prefix in "SYB" for number in range(1, 5))


def canonical_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def duplicate_candidates(fields: dict) -> dict[str, list[str]]:
    """같은 필드의 원문 표현/정규화값 중복을 검수 후보로만 표시한다."""
    groups = defaultdict(set)
    for field, items in fields.items():
        for item in items:
            if item["item_status"] != "present":
                continue
            groups[(field, "source", canonical_text(item["source_value"]))].add(item["item_id"])
            value = deepcopy(item["normalized_value"])
            value.pop("notes", None)
            groups[(field, "value", json.dumps(value, ensure_ascii=False, sort_keys=True))].add(item["item_id"])
    result = defaultdict(set)
    for ids in groups.values():
        if len(ids) > 1:
            for item_id in ids:
                result[item_id].update(ids - {item_id})
    return {key: sorted(value) for key, value in result.items()}


def suggested_scope(field: str, item: dict) -> str:
    value = item.get("normalized_value") or {}
    purpose = (value.get("attribute") or value.get("name") or value.get("action")
               or value.get("channel") or value.get("notes") or item.get("source_value")
               or item["item_status"])
    return f"{field}:{canonical_text(str(purpose))}:{item['item_id']}"


def link_cross_document_repeats(reviews: list[dict]) -> int:
    """문서 간 같은 필드의 공통 표현을 관계 확인 후보로만 연결한다."""
    groups = defaultdict(list)
    for review in reviews:
        for item in review["items"]:
            item["cross_document_repeat_candidates"] = []
            original = item["original_item"]
            if original["item_status"] == "present":
                groups[(item["field_name"], canonical_text(original["source_value"]))].append((review, item))
    count = 0
    for group in groups.values():
        if len({r["document_id"] for r, _ in group}) < 2:
            continue
        count += 1
        for review, item in group:
            item["cross_document_repeat_candidates"] = [
                {"document_id": other["document_id"], "item_id": candidate["item_id"]}
                for other, candidate in group if other["document_id"] != review["document_id"]
            ]
    return count


RECOMMENDATIONS = {
    "quote_not_found": "원본의 해당 구간을 직접 확인하고 인용의 연속성·표기 차이·OCR 누락을 구분하세요. 원문과 다른 인용/값만 수정하며 검색 실패만으로 정답을 삭제하지 마세요.",
    "quote_elsewhere": "인용은 검색되지만 지정 위치와 다릅니다. 추출기별 페이지·절·문단·표·셀 번호 기준을 원본과 대조하고 올바른 위치를 기록하세요.",
    "quote_without_checkable_locator": "인용은 검색됐으나 현재 주소 규칙으로 위치를 확인하지 못했습니다. 원문에서 표/셀 또는 문단 주소와 번호 기준을 정해주세요.",
    "no_quote": "문서 전체에서 해당 정보 없음/적용 불가 판정이 맞는지 확인하세요. 웹 게시글의 정보를 파일 입력에 섞지 마세요.",
    "external_context": "파일 밖 게시글 근거입니다. 현재 평가 입력 범위에 포함되는지 확인하고 파일 단독 정답과 구분하세요.",
    "quote_at_locator": "지정 위치에서 인용을 검색했습니다. 조건·정규화값·근거의 의미·검토 상태가 맞는지는 원문으로 확인해야 합니다.",
    "parse_failed": "파싱/OCR에 실패했습니다. 원본을 직접 열어 검수하고 파서/OCR 원인을 구분하세요.",
}


def build_document_review(label: dict, parsed: dict, *, source_sha256: str, label_sha256: str) -> dict:
    """사람 판정은 모두 pending이며 추천은 정답의 자동 수정안이 아니다."""
    audit = audit_label_evidence(parsed, label, include_items=True)
    categories = {item["item_id"]: item["category"] for item in audit["item_results"]}
    duplicates = duplicate_candidates(label["fields"])
    elements = []
    structure_status = "parse_failed"
    if parsed.get("status") == "success":
        document = build_common_document(parsed)
        elements = [e for e in document["elements"] if e.get("text")]
        try:
            compare_parsed(parsed, label["document"]["document_id"])
            structure_status = "passed"
        except Exception:
            structure_status = "failed_needs_investigation"
    records = []
    for field, values in label["fields"].items():
        for item in values:
            category = categories[item["item_id"]]
            quote = canonical_text(item.get("evidence_quote") or "")
            ranked = []
            if quote:
                for element in elements:
                    text = canonical_text(element["text"])
                    similarity = 1.0 if quote in text else SequenceMatcher(None, quote, text, autojunk=False).ratio()
                    if similarity >= .25:
                        ranked.append((similarity, element))
            contexts = [
                {"similarity": round(similarity, 4), "text": element["text"],
                 "position": element["source_spans"][0]["position"]}
                for similarity, element in sorted(ranked, key=lambda pair: (-pair[0], pair[1]["element_id"]))[:3]
            ]
            problems = []
            if category != "quote_at_locator":
                problems.append(category)
            if item["item_id"] in duplicates:
                problems.append("duplicate_candidate")
            recommendation = RECOMMENDATIONS[category]
            if item["item_id"] in duplicates:
                recommendation += " 같은 필드의 중복 후보와 비교해 독립 조건인지 확인하세요. 자동 병합하지 않습니다."
            records.append({
                "item_id": item["item_id"], "field_name": field,
                "original_item": deepcopy(item), "diagnostic": {"category": category,
                    "schema_validation": "passed", "preprocessing_integrity": structure_status,
                    "semantic_validation": "human_review_required"},
                "duplicate_candidate_ids": duplicates.get(item["item_id"], []),
                "parser_context_candidates": contexts, "problems": problems,
                "recommended_action": recommendation, "proposed_scope": suggested_scope(field, item),
                "scope": "", "decision": "pending", "corrected_item": None,
                "review_note": "", "reviewer": "", "reviewed_at": None,
                "exclude": False, "exclusion_reason": None,
            })
    return {
        "artifact_kind": "human_label_review", "review_schema_version": "1.0.0",
        "document_id": label["document"]["document_id"],
        "title": label["document"]["title"], "source_file": label["document"]["local_file"],
        "source_sha256": source_sha256, "label_sha256": label_sha256,
        "status": "pending", "reviewer": "", "reviewed_at": None,
        "automatic_summary": {**{k: v for k, v in audit.items() if k != "item_results"},
                              "duplicate_candidate_items": len(duplicates)},
        "items": records,
    }


def _safe_target(path: Path) -> Path:
    if not path.resolve().is_relative_to(PRIVATE_ROOT.resolve()) or any(
        part.is_symlink() for part in (path, *path.parents)
    ):
        raise ValueError("검수 출력은 기존 비공개 정답 경로 안에 있어야 합니다.")
    return path


def write_review(path: Path, review: dict) -> dict:
    """같은 해시의 기존 사람 작업은 덮어쓰지 않고 그대로 재사용한다."""
    _safe_target(path)
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if any(existing.get(k) != review[k] for k in ("document_id", "source_sha256", "label_sha256")):
            raise ValueError("기존 검수 기록의 대상 해시가 달라 자동 갱신하지 않습니다.")
        validate_review(existing, review)
        return existing
    with path.open("x", encoding="utf-8") as file:
        json.dump(review, file, ensure_ascii=False, indent=2)
        file.write("\n")
    return review


def validate_review(review: dict, expected: dict) -> None:
    """사람 기록의 원본 바인딩·항목 완전성·판정 상태의 일관성을 확인한다."""
    protected = ("artifact_kind", "review_schema_version", "document_id", "source_sha256",
                 "label_sha256", "title", "source_file")
    if any(review.get(key) != expected.get(key) for key in protected):
        raise ValueError("검수 대상 문서 메타데이터 불일치")
    def valid_date(value):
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

    if review.get("status") not in {"pending", "confirmed"}:
        raise ValueError("지원하지 않는 검수 상태")
    if "completeness_review" in review:
        completeness = review["completeness_review"]
        if (not isinstance(completeness, dict)
                or type(completeness.get("checked")) is not bool
                or ("note" in completeness and not isinstance(completeness["note"], str))
                or (review["status"] == "confirmed" and not completeness["checked"])):
            raise ValueError("누락 검토 기록의 형식 또는 확정 상태 불일치")
    if len(review.get("items", [])) != len(expected["items"]):
        raise ValueError("검수 항목 수 불일치")
    expected_by_id = {i["item_id"]: i for i in expected["items"]}
    ids = [i["item_id"] for i in review["items"]]
    if len(set(ids)) != len(ids) or set(ids) != set(expected_by_id):
        raise ValueError("검수 항목 ID 불일치")
    for item in review["items"]:
        original = expected_by_id[item["item_id"]]
        if item["field_name"] != original["field_name"] or item["original_item"] != original["original_item"]:
            raise ValueError("검수 대상 원본 항목 불일치")
        if item.get("decision") not in {"pending", "approved", "corrected", "deferred"}:
            raise ValueError("지원하지 않는 항목 판정")
        if item["decision"] != "pending" and (
            not isinstance(item.get("reviewer"), str) or not item["reviewer"].strip()
            or not valid_date(item.get("reviewed_at"))
        ):
            raise ValueError("검수자와 검수 일자 필요")
        if item["decision"] in {"approved", "corrected"} and not (item.get("scope") or "").strip():
            raise ValueError("확정 항목의 평가 범위 필요")
        if item["decision"] == "corrected":
            correction = item.get("corrected_item")
            if not isinstance(correction, dict) or correction.get("item_id") != item["item_id"]:
                raise ValueError("수정 항목의 ID 불일치")
        elif item.get("corrected_item") is not None:
            raise ValueError("수정 판정이 아닌 항목에 수정값이 있음")
    if review["status"] == "confirmed" and (
        not all(i["decision"] in {"approved", "corrected"} for i in review["items"])
        or not (review.get("reviewer") or "").strip() or not valid_date(review.get("reviewed_at"))
    ):
        raise ValueError("문서 확정과 항목 검수 상태 불일치")


def build_review_html(reviews: list[dict], *, proposal_manifest: dict | None = None,
                      manifest_sha256: str | None = None, baseline_bundle_sha256: str | None = None,
                      proposal_workspace: dict | None = None) -> str:
    def encoded(value):
        return (json.dumps(value, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
                .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))
    if proposal_manifest is not None:
        validate_manifest(proposal_manifest, reviews, baseline_bundle_sha256)
        if not isinstance(manifest_sha256, str) or len(manifest_sha256) != 64:
            raise ValueError("Proposal manifest SHA-256 required")
        proposal_records = (validate_workspace(proposal_workspace, proposal_manifest, manifest_sha256, reviews)
                            if proposal_workspace is not None else pending_reviews(proposal_manifest))
    elif proposal_workspace is not None:
        raise ValueError("Proposal workspace requires its manifest")
    else:
        proposal_records = []
    data = encoded(reviews)
    fingerprint = hashlib.sha256((data + encoded([manifest_sha256, proposal_records])).encode("utf-8")).hexdigest()
    html = HTML.replace("__PROPOSAL_JS__", PROPOSAL_JS)
    for key, value in (("__PROPOSAL_MANIFEST__", proposal_manifest),
                       ("__PROPOSAL_SHA__", manifest_sha256), ("__PROPOSAL_REVIEWS__", proposal_records),
                       ("__PROPOSAL_ITEM_SCHEMA__", ITEM_SCHEMA), ("__SEED_FINGERPRINT__", fingerprint)):
        html = html.replace(key, encoded(value))
    return html.replace("__REVIEW_DATA__", data)


def restore_bundle(bundle: dict, expected: list[dict]) -> list[dict]:
    """기존 형식의 검수 묶음을 검증하고 사람 기록을 그대로 HTML 입력으로 사용한다."""
    if (bundle.get("artifact_kind") != "human_label_review_bundle"
            or bundle.get("review_schema_version") != "1.0.0"):
        raise ValueError("지원하지 않는 검수 묶음입니다.")
    supplied = bundle.get("reviews")
    if not isinstance(supplied, list) or not supplied:
        raise ValueError("검수 문서가 없습니다.")
    by_id = {review["document_id"]: review for review in expected}
    restored = {}
    for review in supplied:
        key = review["document_id"]
        if key not in by_id or key in restored:
            raise ValueError("등록되지 않았거나 중복된 검수 문서입니다.")
        validate_review(review, by_id[key])
        if by_id[key]["status"] == "confirmed" and any(
            review.get(field) != by_id[key].get(field)
            for field in ("status", "reviewer", "reviewed_at", "completeness_review")
        ):
            raise ValueError("기존 문서 확정 기록과 충돌하는 검수 묶음입니다.")
        incoming = {item["item_id"]: item for item in review["items"]}
        protected = ("decision", "corrected_item", "scope", "review_note", "reviewer",
                     "reviewed_at", "correction_draft", "exclude", "exclusion_reason")
        for item in by_id[key]["items"]:
            if item["decision"] in {"approved", "corrected"} and any(
                item.get(field) != incoming[item["item_id"]].get(field) for field in protected
            ):
                raise ValueError("기존 승인·수정 결과와 충돌하는 검수 묶음입니다.")
        restored[key] = deepcopy(review)
    return [restored.get(review["document_id"], review) for review in expected]


def main(arguments=None) -> int:
    parser = argparse.ArgumentParser(description="비공개 원문 검수 자료 생성(기존 정답 변경 없음)")
    parser.add_argument("--document-ids", nargs="+", help="생략하면 현재 등록표 전체")
    parser.add_argument("--review-bundle", type=Path, help="기존 검수 JSON을 검증해 HTML에 복원 (정답/문서별 기록 불변)")
    parser.add_argument("--proposal-manifest", type=Path, help="기존 기록과 분리하여 검수할 비공개 제안 manifest")
    parser.add_argument("--baseline-review-bundle", type=Path, help="제안 검수 내보내기 재복원 시 원래 manifest에 연결된 검수 묶음")
    options = parser.parse_args(arguments)
    if options.proposal_manifest and not options.review_bundle:
        parser.error("--proposal-manifest requires --review-bundle")
    if options.baseline_review_bundle and not options.proposal_manifest:
        parser.error("--baseline-review-bundle requires --proposal-manifest")
    reviews = []
    try:
        supplied_bundle = (json.loads(options.review_bundle.read_text(encoding="utf-8"))
                           if options.review_bundle else None)
        if supplied_bundle is not None and "proposal_review_workspace" in supplied_bundle and not options.proposal_manifest:
            raise ValueError("Proposal workspace requires --proposal-manifest; refusing to discard review work")
        if options.document_ids is None:
            with (ROOT / "evaluation/documents/document_registry.csv").open(encoding="utf-8") as file:
                options.document_ids = [row["id"] for row in csv.DictReader(file)]
        if not options.document_ids or len(options.document_ids) != len(set(options.document_ids)):
            raise ValueError("검수 문서 ID가 비었거나 중복됩니다.")
        validator = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
        for key in options.document_ids:
            if not key or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for c in key):
                raise ValueError("잘못된 문서 ID")
            label_path = PRIVATE_ROOT / f"{key}_answer.json"
            label = validate_one(label_path, validator)
            source = ROOT / label["document"]["local_file"]
            parsed = parse_document(str(source))
            review = build_document_review(label, parsed, source_sha256=sha256(source), label_sha256=sha256(label_path))
            reviews.append(review if options.proposal_manifest else write_review(PRIVATE_ROOT / f"{key}_review.json", review))
        cross_groups = link_cross_document_repeats(reviews)
        proposal_options = {}
        if options.review_bundle:
            reviews = restore_bundle(supplied_bundle, reviews)
            if options.proposal_manifest:
                if {r["document_id"] for r in reviews} != {r["document_id"] for r in supplied_bundle["reviews"]}:
                    raise ValueError("Proposal review requires the complete baseline bundle")
                reviews = deepcopy(supplied_bundle["reviews"])
                baseline_path = options.baseline_review_bundle or options.review_bundle
                baseline_hash = sha256(baseline_path)
                if options.baseline_review_bundle:
                    bound = json.loads(baseline_path.read_text(encoding="utf-8"))
                    restore_bundle(bound, reviews)
                    if bound["reviews"] != reviews:
                        raise ValueError("Proposal export changed immutable baseline reviews")
                manifest, manifest_hash = load_manifest(options.proposal_manifest, reviews, baseline_hash)
                proposal_options = dict(proposal_manifest=manifest, manifest_sha256=manifest_hash,
                                        baseline_bundle_sha256=baseline_hash,
                                        proposal_workspace=supplied_bundle.get("proposal_review_workspace"))
        target = _safe_target(PRIVATE_ROOT / "review.html")
        target.write_text(build_review_html(reviews, **proposal_options), encoding="utf-8")
    except Exception as exc:
        print(f"ERROR: 검수 자료 생성 실패 ({type(exc).__name__}); 원본·기존 검수 기록을 확인하세요.", file=sys.stderr)
        return 1
    counts = Counter(item["diagnostic"]["category"] for review in reviews for item in review["items"])
    print(json.dumps({"documents": len(reviews), "items": sum(len(r["items"]) for r in reviews),
                      "categories": dict(counts),
                      "decisions": dict(Counter(i["decision"] for r in reviews for i in r["items"])),
                      "confirmed_documents": sum(r["status"] == "confirmed" for r in reviews),
                      "within_document_duplicate_items": sum(bool(i["duplicate_candidate_ids"]) for r in reviews for i in r["items"]),
                      "cross_document_repeat_groups": cross_groups,
                      "output": "evaluation/labels/ground_truth/review.html"}, ensure_ascii=False))
    return 0


HTML = r'''<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' file: data:; object-src 'self' file:; connect-src 'none'">
<title>공고문 정답 검수</title><style>
*{box-sizing:border-box}body{margin:0;background:#f3f5f8;color:#172338;font:15px/1.6 system-ui,sans-serif}header{background:#142842;color:white;padding:24px 32px}h1{margin:0;font-size:26px}header p{margin:6px 0;max-width:1000px}.toolbar{position:sticky;top:0;background:white;padding:12px 24px;border-bottom:1px solid #ccd5df;z-index:2;display:flex;flex-wrap:wrap;gap:12px;align-items:center}input,select,textarea,button{font:inherit;padding:6px;border:1px solid #acb8c8;border-radius:5px}button{background:#174b7d;color:white;cursor:pointer}button.secondary{background:white;color:#174b7d}main{max-width:1500px;margin:auto;padding:24px}.summary{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:20px}.summary span{background:white;border:1px solid #d5dde8;border-radius:6px;padding:8px 14px}.card{background:white;border:1px solid #d4dce7;border-radius:9px;margin:14px 0;overflow:hidden}.card:focus-within{outline:2px solid #3384b2}.head{padding:12px 18px;background:#eaf0f7;display:flex;justify-content:space-between;gap:16px}.body{padding:18px;display:grid;grid-template-columns:1fr 1fr;gap:24px}.wide{grid-column:1/-1}h2{font-size:17px;margin:0}h3{font-size:15px;margin:8px 0}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f5f7fa;padding:12px;margin:6px 0;font-size:13px}blockquote{margin:6px 0;border-left:4px solid #4186b4;padding:12px;background:#f0f6fb;white-space:pre-wrap}a{color:#125789}textarea{width:100%;min-height:85px}.badge{font-size:12px;padding:3px 8px;border-radius:12px;background:#fff2cd;color:#644709}.decision{display:flex;flex-wrap:wrap;gap:10px;align-items:center}.muted{color:#52647a;font-size:13px}.confirmed{padding:12px;background:#e8f4eb;margin:12px 0}.hidden{display:none}.status-line{font-weight:600}.invalid{color:#a12222}.draft-state{padding:8px;background:#fff3d4}.doc-row{padding:8px;border-bottom:1px solid #ccd5df}.card{scroll-margin-top:150px}button:disabled{opacity:.55;cursor:not-allowed}progress{width:110px}#save-status{font-size:13px}.draft-tools{display:flex;gap:8px;flex-wrap:wrap}details{margin:8px 0}.warn{color:#925000}label{display:inline-flex;gap:5px;align-items:center}#error{color:#b02b2b;white-space:pre-wrap}@media(max-width:850px){.body{grid-template-columns:1fr}.toolbar{position:static}header{padding:18px}main{padding:12px}}
</style><header><h1>공고문 정답 검수</h1><p>모든 항목은 사람의 최종 검수 전입니다. 자동 검색·추천·유사 문맥은 확인 보조이며 정답 승인이 아닙니다. 원본과 대조한 뒤 승인·수정·판단 보류를 기록하세요.</p><p class="muted" style="color:#c3d8ee">이 파일은 원문·정답을 포함하는 비공개 자료입니다. 네트워크 전송을 하지 않으며 원본·정답 JSON을 변경하지 않습니다. 브라우저에 임시 저장한 결과는 반드시 JSON으로 내보내 반환하세요.</p></header>
<div class="toolbar"><label id="mode-label" hidden>검수 대상 <select id="mode"><option value="proposals">제안 검수</option><option value="baseline">기존 기록 · 읽기 전용</option></select></label><label id="proposal-filter-label" hidden>제안 분류 <select id="proposal-filter"><option value="pending">미결 제안 · 제외 추천 숨김</option><option value="add">신규 추가 · 미결</option><option value="update">기존 수정·보강 · 미결</option><option value="decision">추가 판단 · 미결</option><option value="visual">시각 확인 필요 · 미결</option><option value="excluded-recommendation">제외 추천</option><option value="deferred">판단 보류</option><option value="done">판정 완료</option><option value="all">모든 제안</option></select></label><label>검수자 <input id="reviewer" placeholder="최종 검수자 이름"></label><label>검수일 <input id="date" type="date"></label><label>분류 <select id="filter"><option value="pending" selected>미검수·보류</option><option value="attention">확인 필요 우선 · 전체 정렬</option><option value="diagnostic">자동 진단상 확인 필요 항목만</option><option value="draft">수정 작업 흔적 · 미완료</option><option value="all">전체 항목</option><option value="quote_not_found">인용 검색 실패</option><option value="location">위치 대조 필요</option><option value="duplicate">문서 내 중복 후보</option><option value="cross">문서 간 공통 표현</option><option value="done">승인·수정</option></select></label><select id="document"><option value="">모든 문서</option></select><button id="export">검수 JSON 내보내기</button><label class="secondary">JSON 불러오기 <input id="import" type="file" accept="application/json"></label><button id="next" class="secondary">다음 미검수로 이동</button><button id="recovery" class="secondary" hidden>충돌한 임시 저장 내보내기</button><button id="recovery-ack" class="secondary" hidden>백업 확인·임시 저장 재개</button><span id="progress" aria-live="polite"></span><span id="save-status" aria-live="polite"></span></div>
<main><div class="summary" id="summary"></div><p id="error" role="alert"></p><details id="documents"><summary id="document-heading">문서별 진행률·누락 검토·최종 확정</summary><div id="document-progress"></div><div id="confirmations"></div></details><p>기본 화면은 미검수·보류만 표시합니다. 자동 인용 일치는 사람 승인이 아닙니다. 초안은 임시 저장되며, 수정 판정은 “수정안 저장·판정 완료”로 확정해야 합니다.</p><div id="proposal-cards" hidden></div><p id="baseline-readonly" hidden>기존 검수 기록은 읽기 전용입니다. 제안 판정은 별도 작업 공간에만 저장되며 이번 검수에서는 문서를 최종 확정하지 않습니다.</p><div id="cards"></div></main><script>
 'use strict';
const initial=__REVIEW_DATA__;
let reviews=structuredClone(initial);
const seedFingerprint=__SEED_FINGERPRINT__;
const proposalManifest=__PROPOSAL_MANIFEST__,proposalManifestSha=__PROPOSAL_SHA__,proposalItemSchema=__PROPOSAL_ITEM_SCHEMA__;
let proposalReviews=__PROPOSAL_REVIEWS__;
const $=id=>document.getElementById(id),esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const labels={quote_not_found:'인용 검색 실패',quote_elsewhere:'다른 위치에서 검색',quote_without_checkable_locator:'위치 확인 불가·검색됨',quote_at_locator:'지정 위치 검색',no_quote:'인용 없음·부재 확인',external_context:'파일 밖 근거',parse_failed:'파싱 실패'};
const fieldLabels={eligibility_conditions:'신청 조건',periods:'기간',final_deadlines:'최종 마감일',required_documents:'제출 서류',application_methods:'신청 방법',required_actions:'해야 할 일'};
const decisionLabels={pending:'미검수',approved:'승인 완료',corrected:'수정 판정 완료',deferred:'판단 보류'};
const storageKey='zette-review:'+initial.map(r=>r.label_sha256).join(':')+(proposalManifest?':proposals:'+proposalManifestSha:'');
let unexported=false,storageFailed=false,recoveryRaw=null,recoveryProtected=false,activeKey=null,lastShown=[];
const dirtyDrafts=new Set();
const same=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
function isDone(i){return ['approved','corrected'].includes(i.decision);}
function hasDraft(i){return typeof i.correction_draft==='string';}
function hasWork(i){return i.decision!=='pending'||!!i.review_note||hasDraft(i)||!!i.scope;}
function humanState(i){return [i.decision,i.corrected_item,i.scope,i.review_note,i.reviewer,i.reviewed_at,i.correction_draft,i.exclude,i.exclusion_reason];}
function documentState(d){return [d.status,d.reviewer,d.reviewed_at,d.completeness_review];}
function hasUnfinishedDraft(i){return i.decision==='pending'&&(hasDraft(i)||!!i.review_note);}
function cacheState(){return {reviews,reviewer:$('reviewer').value,date:$('date').value,seed_fingerprint:seedFingerprint,needs_export:unexported,...(proposalManifest?{proposal_review_workspace:proposalWorkspace()}:{})};}
function save(){
  unexported=true;
  try{if(recoveryProtected)throw Error('충돌한 임시 저장 백업 대기');localStorage.setItem(storageKey,JSON.stringify(cacheState()));storageFailed=false;}
  catch(e){storageFailed=true;$('error').textContent=recoveryProtected?'충돌한 임시 저장을 보호 중입니다. 먼저 충돌 기록을 내보낸 뒤 백업 확인·임시 저장 재개를 선택하세요.':'브라우저 임시 저장 실패: JSON 내보내기로 보관하세요.';}
  $('save-status').textContent=storageFailed?'임시 저장 실패 · 내보내기 필요':'브라우저 임시 저장됨 · 파일 내보내기 필요';
}
function bundle(){return {artifact_kind:'human_label_review_bundle',review_schema_version:'1.0.0',reviews,...(proposalManifest?{proposal_review_workspace:proposalWorkspace()}:{})};}
function downloadRaw(text,name){const blob=new Blob([text],{type:'application/json'});const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);}
function download(data,name){downloadRaw(JSON.stringify(data,null,2),name);}
function priority(i){const c=i.diagnostic.category;return ['quote_not_found','parse_failed'].includes(c)?0:['quote_elsewhere','quote_without_checkable_locator'].includes(c)?1:i.duplicate_candidate_ids.length?2:['no_quote','external_context'].includes(c)?3:4;}
function rows(){return reviews.flatMap((d,di)=>d.items.map((i,ii)=>({d,i,di,ii})));}
function visibleRows(){return rows().filter(({d,i})=>{
  if($('document').value&&d.document_id!==$('document').value)return false;
  const f=$('filter').value,c=i.diagnostic.category;
  return ['all','attention'].includes(f)||f==='diagnostic'&&priority(i)<4||f==='draft'&&hasUnfinishedDraft(i)||f===c||f==='location'&&['quote_elsewhere','quote_without_checkable_locator'].includes(c)||f==='duplicate'&&i.duplicate_candidate_ids.length||f==='cross'&&(i.cross_document_repeat_candidates||[]).length||f==='pending'&&!isDone(i)||f==='done'&&isDone(i);
}).sort((a,b)=>priority(a.i)-priority(b.i)||a.d.document_id.localeCompare(b.d.document_id)||a.i.item_id.localeCompare(b.i.item_id));}
function counts(items){const result={total:items.length,approved:0,corrected:0,deferred:0,pending:0};for(const i of items)result[i.decision]++;result.done=result.approved+result.corrected;return result;}
function countText(c){return `승인 ${c.approved} · 수정 ${c.corrected} · 보류 ${c.deferred} · 미검수 ${c.pending} · 완료 ${c.done}/${c.total} (${c.total?(100*c.done/c.total).toFixed(1):'0.0'}%)`;}
function jsonErrorPosition(text){
  // JSON.parse가 위치를 제공하지 않는 브라우저에서도 첫 구문 오류를 찾는다.
  let at=0,depth=0;
  const fail=()=>{throw at;},space=()=>{while(/[\x20\t\r\n]/.test(text[at]||'!'))at++;};
  function string(){
    at++;
    while(at<text.length){
      const c=text[at++];if(c==='"')return;
      if(c.charCodeAt(0)<32){at--;fail();}
      if(c==='\\'){
        const escape=text[at++];
        if(escape==='u'){for(let n=0;n<4;n++){if(!/[0-9a-f]/i.test(text[at]||'!'))fail();at++;}}
        else if(!escape||!'"\\/bfnrt'.includes(escape)){at--;fail();}
      }
    }
    fail();
  }
  function value(){
    space();if(++depth>512)fail();const c=text[at];
    if(c==='"')string();
    else if(c==='{'||c==='['){
      const object=c==='{',close=object?'}':']';at++;space();
      if(text[at]!==close){while(true){
        if(object){if(text[at]!=='"')fail();string();space();if(text[at++]!==':'){at--;fail();}}
        value();space();if(text[at]===close)break;if(text[at++]!==','){at--;fail();}space();
      }}
      at++;
    }else{
      const token=text.slice(at).match(/^(?:true|false|null|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?)/);
      if(!token)fail();at+=token[0].length;
    }
    depth--;
  }
  try{value();space();if(at!==text.length)fail();}catch(position){return Math.min(text.length,typeof position==='number'?position:at);}
  return Math.min(at,text.length);
}
function draftError(text){
  try{JSON.parse(text);return null;}catch(error){
    const message=error.message;let match=message.match(/position\s+(\d+)/i),line,column;
    if(match){const at=Number(match[1]),parts=text.slice(0,at).split('\n');line=parts.length;column=parts.at(-1).length+1;}
    else if((match=message.match(/line\s+(\d+)\s+column\s+(\d+)/i))){line=Number(match[1]);column=Number(match[2]);}
    if(!line){const parts=text.slice(0,jsonErrorPosition(text)).split('\n');line=parts.length;column=parts.at(-1).length+1;}
    return `JSON 문법 오류${line?` · ${line}행 ${column}열`:''}: ${message}`;
  }
}
function draftStatus(i){return hasDraft(i)?draftError(i.correction_draft)||'JSON 문법 통과 · 의미/Schema와 최종 판정은 별도 확인 필요':'수정 초안 없음';}
function itemState(i){return `${decisionLabels[i.decision]}${hasUnfinishedDraft(i)?' · 수정 작업 흔적 있음 · 최종 판정 필요':''}${i.decision==='corrected'?' · 수정값 확정됨':''}`;}
function refreshProgress(){
  const all=rows(),shown=lastShown.length,c=counts(all.map(x=>x.i));
  $('progress').textContent=`전체 ${c.total} · 현재 표시 ${shown} · 숨김 ${c.total-shown} · ${countText(c)}`;
  $('summary').innerHTML=`<span>${countText(c)}</span><span>표시 ${shown} / 전체 ${c.total} · 숨김 ${c.total-shown}</span><span>수정 작업 흔적 · 미완료 ${all.filter(x=>hasUnfinishedDraft(x.i)).length}</span><span>사람 확정 ${reviews.filter(d=>d.status==='confirmed').length}/${reviews.length}문서</span>`;
  $('document-heading').textContent=`문서별 진행률·누락 검토·최종 확정 · 확정 대기 ${reviews.filter(d=>d.items.every(isDone)&&d.status!=='confirmed').length}문서`;
  $('document-progress').innerHTML=reviews.map((d,di)=>{const dc=counts(d.items);return `<div class="doc-row"><button class="secondary" data-doc="${di}">${esc(d.document_id)}</button> ${countText(dc)} <progress max="${dc.total}" value="${dc.done}"></progress> · ${esc(d.status)}${dc.done===dc.total&&d.status!=='confirmed'?' · <strong>모든 항목 판정 완료: 누락 검토·문서 최종 확정 필요</strong>':''}</div>`;}).join('');
  $('confirmations').innerHTML=reviews.map((d,di)=>{if($('document').value&&d.document_id!==$('document').value)return '';const ready=d.items.every(isDone),check=d.completeness_review||{};return `<div class="confirmed"><strong>${esc(d.document_id)} · ${esc(d.title)}</strong><p>원본 전체와 6개 평가 필드를 비교하여 라벨에 빠진 조건·기간·마감·서류·신청 방법·행동이 있는지 확인하세요. 누락 후보는 아래 메모에 기록하고 해결 전 확정하지 마세요.</p><label><input type="checkbox" data-completeness="${di}" ${check.checked?'checked':''}>원문 대비 누락 항목을 확인했고 미해결 누락이 없습니다</label><textarea aria-label="${esc(d.document_id)} 누락 검토 메모" data-completeness-note="${di}">${esc(check.note||'')}</textarea><label><input type="checkbox" data-confirm="${di}" ${d.status==='confirmed'?'checked':''} ${!ready?'disabled':''}>전체 원문 검수를 마쳤으며 문서를 최종 확정합니다</label>${!ready?' <span>미검수·보류 해결 후 확정 가능</span>':d.status!=='confirmed'?' <strong>최종 확정 대기</strong>':''}${d.status==='confirmed'&&!check.checked?' <span>기존 확정 기록 보존 · 새 누락 점검 기록 없음</span>':''}</div>`;}).join('');
}
function updateItemMeta(di,ii){
  const i=reviews[di].items[ii],key=`${di}:${ii}`;
  const state=document.querySelector(`[data-state="${key}"]`);if(state)state.textContent=itemState(i);
  const select=document.querySelector(`[data-decision="${key}"]`);if(select)select.value=i.decision;
  const meta=document.querySelector(`[data-review-meta="${key}"]`);if(meta)meta.textContent=`검수자: ${i.reviewer||'미입력'} · 검수일: ${i.reviewed_at||'미입력'}`;
  const error=document.querySelector(`[data-json-error="${key}"]`);if(error){error.textContent=draftStatus(i);error.className=hasDraft(i)&&draftError(i.correction_draft)?'invalid':'muted';}
}
function invalidateDocument(d){d.status='pending';d.reviewer='';d.reviewed_at=null;if(d.completeness_review)d.completeness_review.checked=false;}
function guardDrafts(){return dirtyDrafts.size===0||window.confirm('임시 저장 버튼을 누르지 않은 수정 초안이 있습니다. 초안은 메모리에 보존되지만 최종 판정 전입니다. 이동할까요?');}
function validateCompleteness(d){if('completeness_review' in d){const c=d.completeness_review;if(!c||typeof c!=='object'||Array.isArray(c)||typeof c.checked!=='boolean'||('note' in c&&typeof c.note!=='string')||d.status==='confirmed'&&c.checked!==true)throw Error('누락 검토 기록의 형식 또는 확정 상태가 잘못됐습니다.');}}
function validDate(v){if(typeof v!=='string')return false;if(/^\d{4}-\d{2}-\d{2}$/.test(v))return !Number.isNaN(Date.parse(v+'T00:00:00Z'))&&new Date(v+'T00:00:00Z').toISOString().slice(0,10)===v;return /(?:Z|[+-]\d{2}:\d{2})$/.test(v)&&!Number.isNaN(Date.parse(v));}
function validateImport(next){if(!Array.isArray(next)||next.length===0||next.length>initial.length||new Set(next.map(d=>d.document_id)).size!==next.length)throw Error('문서 수/ID가 다릅니다.');for(const d of next){validateCompleteness(d);const original=initial.find(x=>x.document_id===d.document_id);if(!original)throw Error('등록되지 않은 문서입니다.');if(!d||d.source_sha256!==original.source_sha256||d.label_sha256!==original.label_sha256||d.source_file!==original.source_file||d.title!==original.title||d.artifact_kind!==original.artifact_kind||d.review_schema_version!==original.review_schema_version||d.items.length!==original.items.length)throw Error('문서/정답 해시 또는 항목 수가 다릅니다.');if(new Set(d.items.map(i=>i.item_id)).size!==d.items.length)throw Error('중복 항목입니다.');for(const item of original.items){const found=d.items.find(i=>i.item_id===item.item_id);if(!found||found.field_name!==item.field_name||JSON.stringify(found.original_item)!==JSON.stringify(item.original_item))throw Error('기존 정답을 바꾼 검수 파일입니다. 수정안은 corrected_item에 기록하세요.');if(!['pending','approved','corrected','deferred'].includes(found.decision))throw Error('지원하지 않는 항목 판정입니다.');if(found.decision!=='pending'&&(!(found.reviewer||'').trim()||!validDate(found.reviewed_at)))throw Error('검수자/검수일이 없는 판정입니다.');if(isDone(found)&&!(found.scope||'').trim())throw Error('확정 항목의 평가 범위가 없습니다.');if(found.decision==='corrected'&&(!found.corrected_item||found.corrected_item.item_id!==found.item_id))throw Error('수정 항목 ID가 다릅니다.');if(found.decision!=='corrected'&&found.corrected_item!==null)throw Error('수정 판정과 수정값이 다릅니다.');}if(!['pending','confirmed'].includes(d.status))throw Error('지원하지 않는 문서 검수 상태입니다.');if(d.status==='confirmed'&&(!d.items.every(isDone)||!(d.reviewer||'').trim()||!validDate(d.reviewed_at)))throw Error('미검수 항목이 있거나 검수자/일자가 없는 확정 문서입니다.');}}

function mergeReviews(next){
  validateImport(next);
  if(proposalManifest){for(const d of next)if(!same(d,initial.find(x=>x.document_id===d.document_id)))throw Error('제안 검수 중 기존 기록은 읽기 전용입니다.');return structuredClone(reviews);}
  for(const d of next){const current=reviews.find(x=>x.document_id===d.document_id);if(current.status==='confirmed'&&!same(documentState(current),documentState(d)))throw Error(`${d.document_id}: 기존 문서 확정 기록과 충돌합니다.`);for(const i of current.items){const incoming=d.items.find(x=>x.item_id===i.item_id);if(isDone(i)&&!same(humanState(i),humanState(incoming)))throw Error(`${d.document_id} ${i.item_id}: 기존 승인·수정 결과와 충돌합니다. 자동 덮어쓰기를 거부했습니다.`);}}
  return reviews.map(current=>next.find(d=>d.document_id===current.document_id)||current);
}
function pendingConflicts(next){return next.some(d=>{const current=reviews.find(x=>x.document_id===d.document_id);return !!current.completeness_review&&!same(documentState(current),documentState(d))||current.items.some(i=>!isDone(i)&&hasWork(i)&&!same(humanState(i),humanState(d.items.find(x=>x.item_id===i.item_id))));});}
__PROPOSAL_JS__
if(proposalManifest){$('mode-label').hidden=false;$('mode').value='proposals';$('proposal-filter-label').hidden=false;$('proposal-filter').value='pending';}
let savedRaw=null;
try{
  savedRaw=localStorage.getItem(storageKey);const saved=JSON.parse(savedRaw===null?'null':savedRaw);
  if(saved){
    validateImport(saved.reviews);
    if(proposalManifest&&!same(saved.reviews,initial))throw Error('제안 작업 공간의 기존 기록이 변경되었습니다.');
    const sameSeed=saved.seed_fingerprint===seedFingerprint;
    const savedProposals=proposalManifest&&saved.proposal_review_workspace!==undefined?(sameSeed?validateProposalWorkspace(saved.proposal_review_workspace):mergeProposalWorkspace(saved.proposal_review_workspace)):structuredClone(proposalReviews);
    const merged=sameSeed?reviews.map(d=>saved.reviews.find(s=>s.document_id===d.document_id)||d):mergeReviews(saved.reviews);
    if(!sameSeed&&pendingConflicts(saved.reviews))throw Error('현재 포함된 초안·메모와 임시 저장이 다릅니다.');
    reviews=merged;proposalReviews=savedProposals;$('reviewer').value=saved.reviewer||'';$('date').value=saved.date||'';unexported=saved.needs_export!==false;
    $('save-status').textContent=unexported?'임시 저장 복원됨 · 파일 내보내기 필요':'내보낸 작업의 임시 저장 복원됨';
  }
}catch(error){
  recoveryRaw=savedRaw;recoveryProtected=recoveryRaw!==null;
  $('recovery').hidden=!recoveryProtected;$('recovery-ack').hidden=!recoveryProtected;$('error').textContent=`임시 저장을 자동 복원하지 않았습니다: ${error.message} 현재 포함된 결과는 유지됩니다. 충돌한 임시 저장을 먼저 내보내 비교하세요.`;
}
for(const r of reviews)$('document').insertAdjacentHTML('beforeend',`<option value="${esc(r.document_id)}">${esc(r.document_id)} · ${esc(r.title)}</option>`);
function render(){
  const proposalMode=!!proposalManifest&&$('mode').value==='proposals';
  $('proposal-cards').hidden=!proposalMode;$('cards').hidden=proposalMode;$('documents').hidden=proposalMode;
  $('filter').hidden=proposalMode;$('next').hidden=proposalMode;$('proposal-filter-label').hidden=!proposalMode;
  $('baseline-readonly').hidden=!proposalManifest;
  if(proposalMode){renderProposals();return;}
  const shown=visibleRows();lastShown=shown.map(x=>`${x.di}:${x.ii}`);refreshProgress();
$('cards').innerHTML=shown.map(({d,i,di,ii})=>{const viewed=proposalManifest&&i.decision==='corrected'?i.corrected_item:i.original_item;const src='../../'+d.source_file.replace(/^evaluation\//,''),page=viewed.source_location.page;return `<article tabindex="-1" class="card" id="item-${di}-${ii}"><div class="head"><h2>${esc(d.document_id)} · ${esc(i.item_id)} · ${esc(fieldLabels[i.field_name])}</h2><span class="badge">${esc(labels[i.diagnostic.category])}${i.duplicate_candidate_ids.length?' · 중복 후보':''}</span></div><div class="body"><div><h3>${esc(d.title)}</h3><a href="${esc(src+(page?'#page='+page:''))}" target="_blank" rel="noopener">원본 열기${page?' · '+page+'쪽':''}</a> · <a href="${esc(d.document_id)}_answer.json" target="_blank">정답 JSON</a><p class="muted">${esc(d.source_file)}</p><h3>${proposalManifest?'현재 유효값 · 기존 수정 포함':'기존 정답·평가 필드'}</h3><pre>${esc(JSON.stringify(viewed.normalized_value,null,2))}</pre><p>상태: ${esc(viewed.item_status)} · 검토 필요: ${esc(viewed.review_required)}</p><details><summary>기존 항목 전체 JSON</summary><pre>${esc(JSON.stringify(viewed,null,2))}</pre></details></div><div><h3>원문 근거·위치</h3><blockquote>${esc(viewed.evidence_quote??'인용 없음 — 문서 전체에서 정보 부재 여부를 검수하세요.')}</blockquote><pre>${esc(JSON.stringify(viewed.source_location,null,2))}</pre><p class="warn">${esc(i.recommended_action)}</p>${i.duplicate_candidate_ids.length?`<p>같은 문서·필드 중복 후보: ${esc(i.duplicate_candidate_ids.join(', '))}</p>`:''}${(i.cross_document_repeat_candidates||[]).length?`<p>문서 간 공통 표현: ${esc(i.cross_document_repeat_candidates.map(x=>x.document_id+' '+x.item_id).join(', '))} — 서류명·행동 표현 반복만으로 문서 중복이나 같은 분할 그룹으로 확정하지 마세요.</p>`:''}<details><summary>파서 유사 문맥 후보 ${i.parser_context_candidates.length}개 · 의미 일치 미확정</summary>${i.parser_context_candidates.map(c=>`<pre>유사도 ${c.similarity}\n${esc(c.text)}\n위치: ${esc(JSON.stringify(c.position))}</pre>`).join('')}</details><p class="muted">Schema ${esc(i.diagnostic.schema_validation)} · 보존/복원 ${esc(i.diagnostic.preprocessing_integrity)} · 의미 검증은 사람 확인 필요</p></div><div class="wide"><p class="status-line" data-state="${di}:${ii}">${esc(itemState(i))}</p><label>평가 범위(scope) <input style="min-width:55vw" data-scope="${di}:${ii}" value="${esc(i.scope||i.proposed_scope)}"></label><div class="decision"><label>판정 <select data-decision="${di}:${ii}"><option value="pending">미검수</option><option value="approved">승인</option><option value="corrected">수정</option><option value="deferred">판단 보류</option></select></label><button data-approve="${di}:${ii}">이 항목 승인</button><button class="secondary" data-defer="${di}:${ii}">판단 보류</button><button data-approve-next="${di}:${ii}">승인 후 다음</button></div><label>검수 메모·발견 문제·수정 이유</label><textarea data-note="${di}:${ii}">${esc(i.review_note)}</textarea><details ${(i.decision==='corrected'||hasDraft(i))?'open':''}><summary>수정 초안 JSON · 판정 완료 전 / 원본 정답에는 자동 반영되지 않음</summary><textarea style="min-height:250px" data-correction="${di}:${ii}">${esc((i.correction_draft??JSON.stringify(i.corrected_item||i.original_item,null,2)))}</textarea><p data-json-error="${di}:${ii}" role="status">${esc(draftStatus(i))}</p><div class="draft-tools"><button class="secondary" data-draft-save="${di}:${ii}">초안 임시 저장</button><button data-correct="${di}:${ii}">수정안 저장·판정 완료</button><button data-correct-next="${di}:${ii}">수정 완료 후 다음</button></div></details><p class="muted" data-review-meta="${di}:${ii}">검수자: ${esc(i.reviewer||'미입력')} · 검수일: ${esc(i.reviewed_at||'미입력')}</p></div></div></article>`;}).join('');
  for(const {di,ii} of shown)updateItemMeta(di,ii);
  if(proposalManifest){$('cards').innerHTML='<fieldset disabled><legend>기존 기록 · 읽기 전용</legend>'+$('cards').innerHTML+'</fieldset>';$('confirmations').innerHTML='<p>이번 제안 검수에서는 문서 최종 확정이 비활성화됩니다.</p>';}

}
function nextKey(from){const list=rows().filter(x=>!$('document').value||x.d.document_id===$('document').value).sort((a,b)=>priority(a.i)-priority(b.i)||a.d.document_id.localeCompare(b.d.document_id)||a.i.item_id.localeCompare(b.i.item_id));const keys=list.map(x=>`${x.di}:${x.ii}`),at=keys.indexOf(from);return [...list.slice(at+1),...list.slice(0,at+1)].find(x=>!isDone(x.i)&&`${x.di}:${x.ii}`!==from);}
function focusItem(row){if(!row){$('error').textContent='선택한 문서 범위에 남은 미검수·보류 항목이 없습니다.';return;}const key=`${row.di}:${row.ii}`;if(!visibleRows().some(x=>`${x.di}:${x.ii}`===key)){$('filter').value='pending';selectedFilter='pending';render();}const el=$(`item-${row.di}-${row.ii}`);if(el){el.scrollIntoView({block:'start'});el.focus({preventScroll:true});}activeKey=key;}
function record(di,ii,decision,advance=false){
  if(proposalManifest)throw Error('기존 기록은 읽기 전용입니다. 제안 검수에서 판정하세요.');
  const i=reviews[di].items[ii];
  if(decision!=='pending'&&(!$('reviewer').value.trim()||!validDate($('date').value)))throw Error('검수자와 유효한 검수일을 먼저 입력하세요.');
  const scope=document.querySelector(`[data-scope="${di}:${ii}"]`),scopeValue=scope?scope.value.trim():i.scope;
  if(isDone({decision})&&!scopeValue)throw Error('평가 범위를 입력하세요.');
  let correction=null;
  if(decision==='corrected'){
    const area=document.querySelector(`[data-correction="${di}:${ii}"]`),text=area?area.value:i.correction_draft;
    const error=draftError(text);if(error)throw Error(error);
    correction=JSON.parse(text);if(!correction||correction.item_id!==i.item_id)throw Error('수정 항목의 ID를 유지하세요.');
  }else if(decision==='approved'&&hasDraft(i)){
    if(!window.confirm('수정 초안이 있습니다. 수정값 대신 기존 정답을 승인할까요? 초안은 보존됩니다.'))return;
  }
  i.scope=scopeValue;i.corrected_item=correction;i.decision=decision;
  i.reviewer=decision==='pending'?'':$('reviewer').value.trim();i.reviewed_at=decision==='pending'?null:$('date').value;
  dirtyDrafts.delete(`${di}:${ii}`);invalidateDocument(reviews[di]);if(!recoveryProtected)$('error').textContent='';save();render();
  if(advance)focusItem(nextKey(`${di}:${ii}`));
}
function reportError(error){$('error').textContent=error.message;}
let selectedFilter=$('filter').value,selectedDocument=$('document').value,selectedMode=$('mode').value,selectedProposalFilter=$('proposal-filter').value;
document.addEventListener('change',e=>{try{
  const el=e.target;
  if(proposalManifest&&['decision','completeness','confirm'].some(k=>el.dataset[k]!==undefined))throw Error('이번 검수에서 기존 기록·문서 확정을 변경할 수 없습니다.');
  if(el.id==='mode'||el.id==='proposal-filter'){if(!guardDrafts()){el.value=el.id==='mode'?selectedMode:selectedProposalFilter;return;}selectedMode=$('mode').value;selectedProposalFilter=$('proposal-filter').value;render();return;}
  if(el.dataset.decision){const[d,i]=el.dataset.decision.split(':').map(Number);record(d,i,el.value);}
  if(el.dataset.completeness!==undefined){const d=reviews[Number(el.dataset.completeness)];d.completeness_review={...(d.completeness_review||{}),checked:el.checked};d.status='pending';save();refreshProgress();}
  if(el.dataset.confirm!==undefined){
    const d=reviews[Number(el.dataset.confirm)];
    if(el.checked){if(!d.items.every(isDone)||!$('reviewer').value.trim()||!validDate($('date').value)||d.completeness_review?.checked!==true)throw Error('모든 항목의 승인·수정, 누락 검토, 검수자·검수일이 필요합니다.');d.status='confirmed';d.reviewer=$('reviewer').value.trim();d.reviewed_at=$('date').value;d.completeness_review.reviewer=d.reviewer;d.completeness_review.reviewed_at=d.reviewed_at;}
    else{d.status='pending';d.reviewer='';d.reviewed_at=null;}
    save();refreshProgress();
  }
  if(['filter','document'].includes(el.id)){
    if(!guardDrafts()){el.value=el.id==='filter'?selectedFilter:selectedDocument;return;}
    selectedFilter=$('filter').value;selectedDocument=$('document').value;render();
  }
}catch(error){reportError(error);render();}});
document.addEventListener('click',e=>{try{
  const el=e.target;
  for(const [key,decision]of [['proposalApprove','approved'],['proposalCorrect','corrected'],['proposalExclude','excluded'],['proposalDefer','deferred']])if(el.dataset[key]!==undefined){recordProposal(Number(el.dataset[key]),decision);return;}
  const k=el.dataset.approve||el.dataset.defer||el.dataset.correct||el.dataset.approveNext||el.dataset.correctNext;
  if(k){const[d,i]=k.split(':').map(Number);record(d,i,el.dataset.approve||el.dataset.approveNext?'approved':el.dataset.correct||el.dataset.correctNext?'corrected':'deferred',!!(el.dataset.approveNext||el.dataset.correctNext));}
  if(el.dataset.draftSave){dirtyDrafts.delete(el.dataset.draftSave);save();$('save-status').textContent=storageFailed?'임시 저장 실패 · 내보내기 필요':'초안 임시 저장됨 · 최종 판정 전 · 파일 내보내기 필요';}
  if(el.dataset.doc!==undefined&&guardDrafts()){$('document').value=reviews[Number(el.dataset.doc)].document_id;selectedDocument=$('document').value;render();}
}catch(error){reportError(error);}});
document.addEventListener('input',e=>{
  const el=e.target;
  if(el.dataset.proposalNote!==undefined||el.dataset.proposalCorrection!==undefined){const correcting=el.dataset.proposalCorrection!==undefined;updateProposalDraft(Number(correcting?el.dataset.proposalCorrection:el.dataset.proposalNote),correcting?'correction':'note',el.value);return;}
  const k=el.dataset.note||el.dataset.scope||el.dataset.correction;
  if(proposalManifest&&(k||el.dataset.completenessNote!==undefined)){$('error').textContent='기존 기록은 읽기 전용입니다.';return;}
  if(k){
    const[d,idx]=k.split(':').map(Number),i=reviews[d].items[idx];
    i[el.dataset.note?'review_note':el.dataset.correction?'correction_draft':'scope']=el.value;
    if(el.dataset.correction||el.dataset.scope){
      if(el.dataset.scope&&i.corrected_item)i.correction_draft=JSON.stringify(i.corrected_item,null,2);
      i.corrected_item=null;i.decision='pending';i.reviewer='';i.reviewed_at=null;dirtyDrafts.add(k);
    }
    invalidateDocument(reviews[d]);save();if(!storageFailed&&!recoveryProtected)$('error').textContent='';refreshProgress();updateItemMeta(d,idx);
  }
  if(el.dataset.completenessNote!==undefined){const d=reviews[Number(el.dataset.completenessNote)],note=el.value;invalidateDocument(d);d.completeness_review={...(d.completeness_review||{}),checked:false,note};save();}
  if(['reviewer','date'].includes(el.id))save();
});
document.addEventListener('focusin',e=>{
  const card=e.target.closest?.('article.card');if(!card)return;
  const proposal=card.id.match(/^proposal-(\d+)$/),item=card.id.match(/^item-(\d+)-(\d+)$/);
  if(!proposal&&!item)return;
  const key=proposal?`proposal:${proposal[1]}`:`${item[1]}:${item[2]}`;
  if(activeKey&&activeKey!==key&&dirtyDrafts.has(activeKey)&&!guardDrafts()){
    const old=activeKey.split(':');
    $(old[0]==='proposal'?`proposal-${old[1]}`:`item-${old[0]}-${old[1]}`)?.focus({preventScroll:true});return;
  }
  activeKey=key;
});
window.addEventListener('beforeunload',e=>{if(unexported||dirtyDrafts.size||storageFailed){e.preventDefault();e.returnValue='';}});
$('next').onclick=()=>{if(guardDrafts())focusItem(nextKey(activeKey));};
$('export').onclick=()=>{download(bundle(),'human_label_review_results.json');unexported=false;dirtyDrafts.clear();if(!recoveryProtected){try{localStorage.setItem(storageKey,JSON.stringify(cacheState()));storageFailed=false;}catch(error){storageFailed=true;}}$('save-status').textContent='JSON 다운로드 요청됨 · 저장된 파일을 확인하세요.';};
$('recovery').onclick=()=>{if(recoveryRaw!==null)downloadRaw(recoveryRaw,'human_label_review_recovery.localstorage.json');};
$('recovery-ack').onclick=()=>{if(window.confirm('충돌한 임시 저장을 파일로 내보내 안전하게 보관했나요? 확인하면 브라우저 임시 저장을 현재 화면의 결과로 갱신합니다.')){recoveryProtected=false;save();$('recovery-ack').hidden=true;}};
$('import').onchange=async e=>{try{
  const file=e.target.files[0];if(!file)return;
  const data=JSON.parse(await file.text());
  if(data.artifact_kind!=='human_label_review_bundle'||data.review_schema_version!=='1.0.0')throw Error('지원하지 않는 검수 묶음입니다.');
  const merged=mergeReviews(data.reviews);
  const mergedProposals=mergeProposalWorkspace(data.proposal_review_workspace);
  if(pendingConflicts(data.reviews)||proposalManifest&&proposalPendingConflict(mergedProposals)){
    if(!window.confirm('현재 미완료 초안·메모와 가져올 내용이 다릅니다. 현재 결과를 먼저 자동 내보내고 가져올까요? 취소하면 현재 결과를 유지합니다.'))return;
    download(bundle(),'human_label_review_before_import.json');
  }
  if(!guardDrafts())return;
  reviews=merged;proposalReviews=mergedProposals;dirtyDrafts.clear();save();render();$('error').textContent='검수 JSON을 복원했습니다. 기존 승인·수정 결과 충돌 시에는 가져오기를 거부합니다.';
}catch(error){reportError(error);}finally{e.target.value='';}};
render();

</script></html>'''


if __name__ == "__main__":
    raise SystemExit(main())
