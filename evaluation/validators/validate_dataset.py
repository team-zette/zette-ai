#!/usr/bin/env python3
"""비공개 정답표 전체를 검증하고 문서별 항목 수 매니페스트를 만든다."""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from jsonschema import Draft202012Validator, FormatChecker


if __package__:
    from .validation_helpers import lint_answer
else:
    from validation_helpers import lint_answer


ROOT = Path(__file__).resolve().parents[2]
EVALUATION_DIR = ROOT / "evaluation"
LABELS = EVALUATION_DIR / "labels" / "ground_truth"
SCHEMA_DIR = EVALUATION_DIR / "schemas"
SCHEMA = json.loads((SCHEMA_DIR / "answer_key.schema.json").read_text(encoding="utf-8"))
REGISTRY = EVALUATION_DIR / "documents" / "document_registry.csv"
MANIFEST = EVALUATION_DIR / "labels" / "label_manifest.csv"
EXPECTED_DOCUMENTS = 12
EXPECTED_ITEMS = 309


def sha256(path: Path) -> str:
    """파일의 SHA-256 해시를 반환한다."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_one(path: Path, validator: Draft202012Validator) -> dict:
    """정답표 한 건과 연결된 원본 파일을 검증한다."""
    if not path.resolve().is_relative_to(LABELS.resolve()) or any(
        p.is_symlink() for p in (path, *path.parents)
    ):
        raise AssertionError("정답 파일이 비공개 경계를 벗어남")
    data = json.loads(path.read_text(encoding="utf-8"))
    validator.validate(data)
    for field_name, items in data["fields"].items():
        if not items:
            raise AssertionError(f"{path.name}: {field_name}가 비어 있음")
    lint_errors = lint_answer(data)
    if lint_errors:
        raise AssertionError(f"{path.name}: {'; '.join(lint_errors)}")

    document_id = data["document"]["document_id"]
    if path.name != f"{document_id}_answer.json":
        raise AssertionError(f"{path.name}: document_id와 파일명이 일치하지 않음")
    source_path = ROOT / data["document"]["local_file"]
    original_root = EVALUATION_DIR / "documents" / "originals"
    if not source_path.resolve().is_relative_to(original_root.resolve()) or any(
        p.is_symlink() for p in (source_path, *source_path.parents)
    ):
        raise AssertionError("원본 파일이 비공개 경계를 벗어남")
    if not source_path.exists():
        raise AssertionError(f"{path.name}: 원문 파일 없음")
    if sha256(source_path) != data["document"].get("sha256"):
        raise AssertionError(f"{path.name}: 원문 SHA-256 불일치")
    return data


def validate_registry_alignment(
    labels: list[dict], registry_rows: list[dict]
) -> list[str]:
    """등록표, 정답표, 원본 경로와 해시의 일치를 검사한다."""
    errors: list[str] = []
    registry_ids = [row["id"] for row in registry_rows]
    label_ids = [data["document"]["document_id"] for data in labels]
    if len(registry_ids) != len(set(registry_ids)):
        errors.append("등록표에 중복 document_id가 있음")
    if len(label_ids) != len(set(label_ids)):
        errors.append("정답표에 중복 document_id가 있음")

    registry_by_id = {row["id"]: row for row in registry_rows}
    label_by_id = {data["document"]["document_id"]: data for data in labels}
    unknown = sorted(set(label_by_id) - set(registry_by_id))
    missing = sorted(set(registry_by_id) - set(label_by_id))
    if unknown:
        errors.append(f"등록표에 없는 정답표 document_id: {unknown}")
    if missing:
        errors.append(f"정답표가 없는 등록표 document_id: {missing}")

    for document_id in sorted(set(registry_by_id) & set(label_by_id)):
        row = registry_by_id[document_id]
        document = label_by_id[document_id]["document"]
        expected_path = (
            Path("evaluation/documents") / row["local_file"]
        ).as_posix()
        if document["local_file"] != expected_path:
            errors.append(f"{document_id}: 등록표와 원본 파일 경로가 다름")
        if document.get("sha256") != row["sha256"]:
            errors.append(f"{document_id}: 등록표와 정답표 SHA-256이 다름")
    return errors


def audit_group_splits(rows: list[dict]) -> dict:
    """확인된 그룹·동일 바이트·동일 게시글의 분할 누출과 미확정을 구분한다."""
    parents = list(range(len(rows)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    seen = {}
    for index, row in enumerate(rows):
        url = urlsplit(row["source_page_url"])
        query = parse_qsl(url.query, keep_blank_values=True)
        posting_keys = {"articleNo", "pblancId", "pstSn", "sc_pstSn", "sprtInfoId",
                        "bbs_seq", "seq", "no", "noticeSeq", "nttId", "dataSid"}
        navigation_keys = {"pageIndex", "pageNo", "page", "startPage", "recordCountPerPage",
                           "orderBy", "searchCondition", "searchKeyword", "paging", "viewType"}
        if any(key in posting_keys and value for key, value in query):
            query = [(key, value) for key, value in query
                     if key not in navigation_keys and not key.startswith("utm_")]
        canonical_url = urlunsplit((url.scheme.lower(), url.netloc.lower(), url.path,
                                   urlencode(sorted(query)), ""))
        identities = [("sha256", row["sha256"]), ("source", canonical_url)]
        for field in ("source_group_id", "template_group_id"):
            if row.get(field):
                identities.append((field, row[field]))
        for identity in identities:
            if identity in seen:
                parents[root(index)] = root(seen[identity])
            else:
                seen[identity] = index
    groups = {}
    for index, row in enumerate(rows):
        groups.setdefault(root(index), []).append(row)
    errors = []
    for group in groups.values():
        splits = {row.get("split") for row in group} & {"development", "validation", "locked"}
        if len(splits) > 1:
            errors.append("group_split_leakage:" + ",".join(sorted(r["id"] for r in group)))
    pending = [row["id"] for row in rows if (
        row.get("relationship_review_status") != "confirmed"
        or row.get("split") not in {"development", "validation", "locked"}
        or not row.get("source_group_id")
        or row.get("split_history_status") != "frozen_before_labels"
    )]
    return {"errors": errors, "pending_document_ids": sorted(pending),
            "connected_groups": len(groups),
            "independent_split_verified": bool(rows) and not errors and not pending}


def assert_schema_rejected(
    validator: Draft202012Validator, data: dict, label: str
) -> None:
    """스키마 음성 테스트가 거부되는지 확인한다."""
    if not list(validator.iter_errors(data)):
        raise AssertionError(f"잘못된 사례가 스키마에서 거부되지 않음: {label}")


def assert_lint_rejected(data: dict, expected: str, label: str) -> None:
    """공통 의미 음성 테스트가 거부되는지 확인한다."""
    errors = lint_answer(data)
    if not any(expected in error for error in errors):
        raise AssertionError(
            f"잘못된 사례가 의미 검증에서 거부되지 않음: {label} ({errors})"
        )


def run_negative_tests(validator: Draft202012Validator, base: dict) -> None:
    """기존 스키마·의미 규칙의 음성 테스트를 실행한다."""
    invalid = copy.deepcopy(base)
    invalid["fields"]["eligibility_conditions"][0]["item_status"] = "not_found"
    assert_schema_rejected(validator, invalid, "not_found + normalized_value present")

    invalid = copy.deepcopy(base)
    docs = invalid["fields"]["required_documents"]
    docs[1]["item_id"] = docs[0]["item_id"]
    assert_lint_rejected(invalid, "중복 item_id", "동일 문서 내 중복 ID")

    invalid = copy.deepcopy(base)
    invalid["fields"]["required_actions"][0]["normalized_value"][
        "dependency_item_ids"
    ] = ["DOC-999"]
    assert_lint_rejected(invalid, "존재하지 않는 dependency", "존재하지 않는 참조")

    invalid = copy.deepcopy(base)
    alternatives = [
        item for item in invalid["fields"]["required_documents"]
        if item["normalized_value"].get("alternative_group_id")
    ]
    target_group = alternatives[0]["normalized_value"]["alternative_group_id"]
    same_group = [
        item for item in alternatives
        if item["normalized_value"]["alternative_group_id"] == target_group
    ]
    same_group[0]["normalized_value"]["alternative_set_operator"] = (
        "all_of"
        if same_group[0]["normalized_value"]["alternative_set_operator"] == "any_of"
        else "any_of"
    )
    assert_lint_rejected(
        invalid,
        "대안 세트 연산자가 일치하지 않음",
        "대체서류 AND/OR 불일치",
    )

    invalid = copy.deepcopy(base)
    invalid["fields"]["periods"][0]["normalized_value"].update({
        "start_iso": "2026-09-01T10:00:00+09:00",
        "end_iso": "2026-08-31T18:00:00+09:00",
    })
    assert_lint_rejected(invalid, "시작이 종료보다 늦음", "역전된 기간")

    invalid = copy.deepcopy(base)
    invalid["fields"]["final_deadlines"][0]["normalized_value"][
        "end_iso"
    ] = "2026-09-01T18:00:00+09:00"
    assert_lint_rejected(
        invalid, "단일 시점의 시작·종료가 다름", "단일 시점 불일치"
    )

    invalid = copy.deepcopy(base)
    alternative = next(
        item for item in invalid["fields"]["required_documents"]
        if item["normalized_value"].get("alternative_group_id")
    )
    alternative["normalized_value"]["requiredness"] = "required"
    assert_lint_rejected(
        invalid, "개별 서류가 required", "any_of 개별 서류의 잘못된 필수값"
    )


def main(arguments=()) -> None:
    """비공개 데이터셋 전체 검증을 실행한다."""
    parser = argparse.ArgumentParser(description="원본·정답·등록표 구조와 분할 그룹 검사")
    parser.add_argument("--allow-expansion", action="store_true",
                        help="기존 12건 스냅샷 대신 확장 등록표와 정답 전체의 일치를 검사")
    options = parser.parse_args(arguments)
    if not LABELS.is_dir():
        raise SystemExit(
            "ERROR: 비공개 정답 라벨 디렉터리가 없습니다: "
            f"{LABELS.relative_to(ROOT)}"
        )
    label_paths = sorted(LABELS.glob("*_answer.json"))
    if (len(label_paths) < EXPECTED_DOCUMENTS if options.allow_expansion
            else len(label_paths) != EXPECTED_DOCUMENTS):
        raise SystemExit(
            "ERROR: 비공개 실제 데이터셋 검증에는 "
            "정답 JSON 12개가 필요합니다. "
            f"현재 {len(label_paths)}개입니다."
        )

    Draft202012Validator.check_schema(SCHEMA)
    validator = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
    rows: list[dict] = []
    labels: list[dict] = []
    for path in label_paths:
        data = validate_one(path, validator)
        labels.append(data)
        counts = {
            field: len(items) for field, items in data["fields"].items()
        }
        all_items = [item for items in data["fields"].values() for item in items]
        rows.append({
            "document_id": data["document"]["document_id"],
            "label_file": str(path.relative_to(EVALUATION_DIR)),
            **counts, "total_items": len(all_items),
            "present": sum(x["item_status"] == "present" for x in all_items),
            "not_found": sum(x["item_status"] == "not_found" for x in all_items),
            "insufficient_evidence": sum(
                x["item_status"] == "insufficient_evidence" for x in all_items
            ),
            "not_applicable": sum(x["item_status"] == "not_applicable" for x in all_items),
            "review_required": sum(x["review_required"] for x in all_items),
            "label_sha256": sha256(path),
        })
        print(f"PASS: {path.name} ({len(all_items)} items)")

    registry_rows = list(csv.DictReader(REGISTRY.open(encoding="utf-8")))
    if not options.allow_expansion and len(registry_rows) != EXPECTED_DOCUMENTS:
        raise AssertionError(
            f"등록표 문서 수가 {EXPECTED_DOCUMENTS}개가 아님: {len(registry_rows)}"
        )
    alignment_errors = validate_registry_alignment(labels, registry_rows)
    if alignment_errors:
        raise AssertionError("; ".join(alignment_errors))
    print(f"PASS: registry-label alignment ({len(registry_rows)} documents)")
    group_audit = audit_group_splits(registry_rows)
    if group_audit["errors"]:
        raise AssertionError("; ".join(group_audit["errors"]))
    print("PASS: declared group split leakage check; "
          f"pending={len(group_audit['pending_document_ids'])}; "
          f"independent_split_verified={group_audit['independent_split_verified']}")
    registry_by_id = {row["id"]: row for row in registry_rows}
    for row in rows:
        registered = registry_by_id[row["document_id"]]
        for field in ("human_review_status", "split", "source_group_id", "dataset_version"):
            row[field] = registered.get(field) or "unconfirmed"

    synthetic = json.loads((EVALUATION_DIR / "examples" / "synthetic_example.json").read_text(encoding="utf-8"))
    run_negative_tests(validator, synthetic)
    print("PASS: negative schema and semantic tests")

    total_items = sum(row["total_items"] for row in rows)
    if not options.allow_expansion and total_items != EXPECTED_ITEMS:
        raise AssertionError(f"정답 항목 수가 {EXPECTED_ITEMS}개가 아님: {total_items}")

    with MANIFEST.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"PASS: {len(rows)} documents, {total_items} items")
    print(f"PASS: manifest -> {MANIFEST.relative_to(ROOT)}")


if __name__ == "__main__":
    import sys
    from jsonschema.exceptions import ValidationError
    try:
        main(sys.argv[1:])
    except (AssertionError, ValueError, OSError, ValidationError, KeyError, TypeError):
        print("ERROR: 데이터셋 구조·참조·그룹 또는 파일을 확인하세요.", file=sys.stderr)
        sys.exit(1)
