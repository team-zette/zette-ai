import json
import sys
import argparse
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

EXAMPLES_PATH = (
    ROOT
    / "evaluation"
    / "examples"
    / "extraction_prompt_examples.json"
)

OUTPUT_DIR = ROOT / "debug_outputs"

FIELD_NAMES = [
    "eligibility_conditions",
    "periods",
    "final_deadlines",
    "required_documents",
    "application_methods",
    "required_actions",
]

# 핵심 정보에 해당하는 정규화 속성
CORE_KEYS = {
    "eligibility_conditions": [
        "attribute",
        "comparator",
        "value",
        "unit",
    ],
    "periods": [
        "date_type",
        "start_iso",
        "end_iso",
        "conflict_values",
    ],
    "final_deadlines": [
        "date_type",
        "start_iso",
        "end_iso",
        "conflict_values",
    ],
    "required_documents": [
        "name",
        "requiredness",
    ],
    "application_methods": [
        "channel",
        "endpoint",
    ],
    "required_actions": [
        "action",
        "actor",
        "mandatory",
        "timing_relation",
    ],
}

# 세부 속성 중 별도로 확인할 항목
DETAIL_KEYS = {
    "eligibility_conditions": [
        "subject",
        "condition",
        "exceptions",
    ],
    "periods": [
        "precision",
        "timezone",
    ],
    "final_deadlines": [
        "precision",
        "timezone",
    ],
    "required_documents": [
        "condition",
        "accepted_formats",
        "document_medium",
    ],
    "application_methods": [],
    "required_actions": [
        "dependency_item_ids",
        "due_date",
    ],
}


def load_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def load_expected(example_id):
    data = load_json(EXAMPLES_PATH)

    examples = (
        data["examples"]
        if isinstance(data, dict)
        else data
    )

    for example in examples:
        if example.get("example_id") == example_id:
            return example["expected_response"]

    raise ValueError(
        f"정답 예시를 찾을 수 없습니다: {example_id}"
    )


def load_actual(example_id):
    path = OUTPUT_DIR / f"{example_id}_success.json"

    if not path.exists():
        raise FileNotFoundError(
            f"Gemini 성공 결과 파일이 없습니다: {path}\n"
            "먼저 Gemini 추출을 성공적으로 실행해야 합니다."
        )

    return load_json(path)


def get_fields(result):
    if not isinstance(result, dict):
        raise ValueError("응답은 JSON 객체여야 합니다.")

    fields = result.get("fields", {})

    if not isinstance(fields, dict):
        raise ValueError("fields는 JSON 객체여야 합니다.")

    return fields


def normalize_value(value):
    """
    비교용 정규화.

    - 객체 키 순서 무시
    - None 값인 객체 속성 제거
    - 배열 순서는 유지
    """
    if isinstance(value, dict):
        return {
            key: normalize_value(item)
            for key, item in sorted(value.items())
            if item is not None
        }

    if isinstance(value, list):
        return [
            normalize_value(item)
            for item in value
        ]

    return value


def select_keys(value, keys):
    """
    정규화 객체에서 평가 대상 속성만 추출.
    """
    if value is None:
        return None

    if not isinstance(value, dict):
        return normalize_value(value)

    return normalize_value({
        key: value.get(key)
        for key in keys
    })


def to_key(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
    )


def item_signature(item, field_name):
    """
    항목 매칭에 사용할 핵심 정보.

    상태도 포함하므로 present와 not_found를
    같은 항목으로 잘못 매칭하지 않는다.
    """
    return to_key({
        "status": item.get("item_status"),
        "core": select_keys(
            item.get("normalized_value"),
            CORE_KEYS[field_name],
        ),
    })


def compare_multiset(expected_values, actual_values):
    """
    순서는 무시하지만 항목 개수는 보존한다.
    """
    expected_counter = Counter(
        to_key(value)
        for value in expected_values
    )

    actual_counter = Counter(
        to_key(value)
        for value in actual_values
    )

    return (
        expected_counter == actual_counter,
        expected_counter - actual_counter,
        actual_counter - expected_counter,
    )


def print_difference(label, missing, extra):
    if missing:
        print(f"  [정답에만 있음] {label}")
        for value, count in missing.items():
            print(f"    - {value} ({count}개)")

    if extra:
        print(f"  [Gemini에만 있음] {label}")
        for value, count in extra.items():
            print(f"    - {value} ({count}개)")


def compare_details(field_name, expected_items, actual_items):
    """
    핵심 정보가 동일한 항목끼리만 세부 속성을 비교한다.

    같은 핵심 정보를 가진 항목이 여러 개라면,
    세부 값의 집합을 비교한다.

    이 방식은 1차 진단용이며 복잡한 의미적
    일대일 매칭을 수행하지 않는다.
    """
    expected_groups = {}
    actual_groups = {}

    for item in expected_items:
        signature = item_signature(item, field_name)
        expected_groups.setdefault(signature, []).append(item)

    for item in actual_items:
        signature = item_signature(item, field_name)
        actual_groups.setdefault(signature, []).append(item)

    detail_keys = DETAIL_KEYS[field_name]

    if not detail_keys:
        return True, 0

    differences = 0

    for signature in sorted(
        set(expected_groups) & set(actual_groups)
    ):
        expected_group = expected_groups[signature]
        actual_group = actual_groups[signature]

        expected_details = [
            select_keys(
                item.get("normalized_value"),
                detail_keys,
            )
            for item in expected_group
        ]

        actual_details = [
            select_keys(
                item.get("normalized_value"),
                detail_keys,
            )
            for item in actual_group
        ]

        match, missing, extra = compare_multiset(
            expected_details,
            actual_details,
        )

        if not match:
            differences += 1
            print("  세부 속성 차이 발견:")
            print_difference(
                "세부 속성",
                missing,
                extra,
            )

    # 핵심 정보가 다른 항목은 세부 비교에서 제외
    # 전체 세부 일치로 간주하지 않음
    # 핵심 정보별 항목 개수도 비교한다.
    # 집합(set)만 비교하면 동일 항목이 여러 번 등장하는 차이를 놓친다.
    expected_counts = {
        signature: len(items)
        for signature, items in expected_groups.items()
    }
    actual_counts = {
        signature: len(items)
        for signature, items in actual_groups.items()
    }
    unmatched = expected_counts != actual_counts

    return differences == 0 and not unmatched, differences


def find_duplicate_candidates(items, field_name):
    """
    동일 핵심 정보가 여러 번 나타나는 그룹 탐지.

    정답에도 반복되는 경우가 있으므로
    중복 오류로 확정하지 않는다.
    """
    signatures = Counter(
        item_signature(item, field_name)
        for item in items
        if item.get("item_status") == "present"
    )

    return {
        signature: count
        for signature, count in signatures.items()
        if count > 1
    }


def evaluate_field(field_name, expected_items, actual_items):
    print(f"\n{'-' * 60}")
    print(f"[{field_name}]")
    print(f"{'-' * 60}")

    print(f"정답 항목 수: {len(expected_items)}")
    print(f"Gemini 항목 수: {len(actual_items)}")

    expected_statuses = Counter(
        item.get("item_status")
        for item in expected_items
    )

    actual_statuses = Counter(
        item.get("item_status")
        for item in actual_items
    )

    status_match = expected_statuses == actual_statuses

    print(
        "상태 분포: "
        + ("일치" if status_match else "불일치")
    )

    if not status_match:
        print(f"  정답: {dict(expected_statuses)}")
        print(f"  Gemini: {dict(actual_statuses)}")

    expected_core = [
        {
            "status": item.get("item_status"),
            "core": select_keys(
                item.get("normalized_value"),
                CORE_KEYS[field_name],
            ),
        }
        for item in expected_items
    ]

    actual_core = [
        {
            "status": item.get("item_status"),
            "core": select_keys(
                item.get("normalized_value"),
                CORE_KEYS[field_name],
            ),
        }
        for item in actual_items
    ]

    core_match, missing, extra = compare_multiset(
        expected_core,
        actual_core,
    )

    print(
        "핵심 정보: "
        + ("일치" if core_match else "불일치")
    )

    if not core_match:
        print_difference(
            "핵심 정보",
            missing,
            extra,
        )

    detail_match, detail_difference_count = (
        compare_details(
            field_name,
            expected_items,
            actual_items,
        )
    )

    if not core_match:
        print("세부 속성: 일부 비교 불가 (핵심 정보 불일치)")
    else:
        print(
            "세부 속성: "
            + ("일치" if detail_match else "불일치")
        )

    expected_duplicates = find_duplicate_candidates(
        expected_items,
        field_name,
    )

    actual_duplicates = find_duplicate_candidates(
        actual_items,
        field_name,
    )

    if actual_duplicates:
        print(
            "중복 후보: "
            f"{len(actual_duplicates)}개 그룹"
        )

        if actual_duplicates == expected_duplicates:
            print(
                "  정답에도 동일한 반복 구조가 존재합니다."
            )
        else:
            print(
                "  정답과 반복 구조가 다릅니다. "
                "수동 확인이 필요합니다."
            )

    return {
        "field": field_name,
        "status_match": status_match,
        "core_match": core_match,
        "detail_match": (
            detail_match if core_match else False
        ),
        "detail_difference_groups": detail_difference_count,
        "duplicate_candidate_groups": len(
            actual_duplicates
        ),
    }


def evaluate(example_id):
    expected = load_expected(example_id)
    actual = load_actual(example_id)

    expected_fields = get_fields(expected)
    actual_fields = get_fields(actual)

    print("=" * 60)
    print("Gemini 추출 품질 평가 v2")
    print(f"테스트 문서: {example_id}")
    print("=" * 60)

    results = []

    for field_name in FIELD_NAMES:
        expected_items = expected_fields.get(
            field_name, []
        )

        actual_items = actual_fields.get(
            field_name, []
        )

        result = evaluate_field(
            field_name,
            expected_items,
            actual_items,
        )

        results.append(result)

    total = len(FIELD_NAMES)

    status_matches = sum(
        result["status_match"]
        for result in results
    )

    core_matches = sum(
        result["core_match"]
        for result in results
    )

    detail_matches = sum(
        result["detail_match"]
        for result in results
    )

    duplicate_groups = sum(
        result["duplicate_candidate_groups"]
        for result in results
    )

    print("\n" + "=" * 60)
    print("최종 평가 요약")
    print("=" * 60)

    print(
        f"상태 분포 일치: {status_matches}/{total}"
    )

    print(
        f"핵심 정보 일치: {core_matches}/{total}"
    )

    print(
        f"세부 속성 일치: {detail_matches}/{total}"
    )

    print(
        f"중복 후보 그룹: {duplicate_groups}"
    )

    print("\n[주의]")
    print(
        "- 위 수치는 필드 단위 비교 결과입니다."
    )
    print(
        "- 정밀도(Precision)와 재현율(Recall)은 아닙니다."
    )
    print(
        "- 표현이 다른 동의어는 자동으로 판별하지 않습니다."
    )
    print(
        "- 동일 핵심 정보의 반복은 정답과 비교해 해석해야 합니다."
    )

    return results


def replay_function_paths(example_ids, preprocessing):
    """외부 호출 없이 A/B/C와 선택한 전처리 경계를 기능 재생한다."""
    from evaluation.pipeline_runner import (
        run_fixture_comparison,
        run_preprocessing_comparison,
    )
    from extraction import PreprocessingMode

    modes = {
        "on": [PreprocessingMode.ON],
        "off": [PreprocessingMode.OFF],
        "both": [PreprocessingMode.OFF, PreprocessingMode.ON],
    }[preprocessing]
    comparisons = [
        run_fixture_comparison(example_id, preprocessing_mode=mode)
        for example_id in example_ids
        for mode in modes
    ]
    return {
        "description": (
            "합성 fixture의 기능 경로 재생 결과이며 실제 Gemini 호출, 정확도, "
            "토큰, 지연 또는 비용 측정 결과가 아니다."
        ),
        "synthetic": True,
        "execution_origin": "FIXTURE_REPLAY",
        "measurement_status": "not_measured",
        "performance_evaluation": False,
        "comparisons": comparisons,
        "preprocessing_boundary_comparisons": (
            [run_preprocessing_comparison(example_id) for example_id in example_ids]
            if preprocessing == "both"
            else []
        ),
    }


def _run_replay_cli(arguments):
    parser = argparse.ArgumentParser(
        prog="python -m ai.evaluate_extraction replay",
        description="합성 A/B/C 기능 경로를 외부 호출 없이 재생합니다.",
    )
    parser.add_argument(
        "example_id",
        choices=["all", "multiple_schedules", "conflicting_deadlines", "missing_information"],
    )
    parser.add_argument(
        "--preprocessing",
        choices=["on", "off", "both"],
        default="both",
    )
    parser.add_argument("--output", type=Path)
    options = parser.parse_args(arguments)
    example_ids = (
        ["multiple_schedules", "conflicting_deadlines", "missing_information"]
        if options.example_id == "all"
        else [options.example_id]
    )
    result = replay_function_paths(example_ids, options.preprocessing)
    serialized = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if options.output is not None:
        options.output.write_text(serialized, encoding="utf-8")
        print(f"합성 기능 재생 결과 저장: {options.output}")
    else:
        print(serialized, end="")
    return 0


def _run_metrics_cli(arguments):
    """확정 평가 계약의 입력 묶음을 집계하며 실제 상세 출력은 비공개에 저장한다."""
    from evaluation.extraction_metrics import EvaluationInputError, evaluate_extractions

    parser = argparse.ArgumentParser(prog="python -m ai.evaluate_extraction metrics")
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path)
    options = parser.parse_args(arguments)
    try:
        bundle = load_json(options.input)
        origin = bundle["evaluation_origin"]
        if origin == "actual":
            private_root = ROOT / "evaluation" / "validation_reports"
            output = options.output
            if output is None or output.suffix != ".json":
                raise EvaluationInputError("실제 평가 상세 결과에는 비공개 JSON 출력 경로가 필요합니다.")
            # 링크를 통해 공개 경로로 저장되지 않도록 실제 경로와 모든 부모를 검사한다.
            absolute_output = output.absolute()
            if not absolute_output.is_relative_to(private_root) or any(
                path.is_symlink() for path in (absolute_output, *absolute_output.parents)
            ):
                raise EvaluationInputError("실제 상세 출력은 evaluation/validation_reports 내부여야 합니다.")
            if not absolute_output.resolve().is_relative_to(private_root.resolve()):
                raise EvaluationInputError("실제 상세 출력 경로가 비공개 경계를 벗어납니다.")
        result = evaluate_extractions(
            cases=bundle["cases"], outcomes=bundle["outcomes"], evaluation_origin=origin,
            supported_fields=bundle.get("supported_fields", FIELD_NAMES),
        )
        serialized = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        if options.output is not None:
            options.output.parent.mkdir(parents=True, exist_ok=True)
            # 기존 결과를 묵시적으로 덮어쓰지 않는다.
            with options.output.open("x", encoding="utf-8") as file:
                file.write(serialized)
            print("PASS: 평가 집계 결과 저장")
        else:
            print(serialized, end="")
    except (EvaluationInputError, OSError, ValueError, KeyError, TypeError):
        # 입력 파일·JSON 오류가 비공개 원문값을 출력하지 않도록 상세 예외를 숨긴다.
        print("ERROR: 평가 입력·출력 경로 또는 계약을 확인하세요.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "metrics":
        raise SystemExit(_run_metrics_cli(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "replay":
        raise SystemExit(_run_replay_cli(sys.argv[2:]))

    example_id = (
        sys.argv[1]
        if len(sys.argv) > 1
        else "conflicting_deadlines"
    )

    try:
        evaluate(example_id)
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"\n[ERROR] {exc}")
        sys.exit(1)
