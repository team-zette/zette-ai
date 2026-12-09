
import argparse
import json
import mimetypes
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry


ROOT = Path(__file__).resolve().parents[1]

SCHEMA_DIR = ROOT / "docs" / "schemas" / "legacy"

SUCCESS_SCHEMA = (
    SCHEMA_DIR / "analysis_success-0.1.2.bundle.schema.json"
)

FAILURE_SCHEMA = (
    SCHEMA_DIR / "analysis_failure-0.1.2.schema.json"
)

def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def validate_response(result):
    status = result.get("status")

    if status == "success":
        schema_path = SUCCESS_SCHEMA
    elif status == "failure":
        schema_path = FAILURE_SCHEMA
    else:
        raise ValueError("알 수 없는 응답 상태입니다.")

    validator = Draft202012Validator(
        load_json(schema_path),
        registry=Registry(),
        format_checker=FormatChecker(),
    )

    errors = list(validator.iter_errors(result))

    if errors:
        print("FAIL: JSON Schema 검증 실패")

        for error in errors:
            print(
                "오류 위치:",
                ".".join(map(str, error.absolute_path)),
                "| 검증 규칙:",
                error.validator,
            )

        return False

    print("PASS: JSON Schema 검증 완료")
    return True


def check_document(file_path, base_url):
    if not file_path.is_file():
        raise FileNotFoundError(file_path)

    now = datetime.now(timezone.utc)

    metadata = {
        "analysis_job_id": f"live-{uuid4().hex[:12]}",
        "attempt_id": "attempt-001",
        "requested_at": now.isoformat(),
        "result_schema_version": "1.0.0",
        "language": "ko",
        "timezone": "Asia/Seoul",
        "deadline_at": (
            now + timedelta(minutes=3)
        ).isoformat(),
    }

    media_type = (
        mimetypes.guess_type(file_path.name)[0]
        or "application/octet-stream"
    )

    print("\n" + "=" * 60)
    print("테스트 파일:", file_path.name)
    print("요청 ID:", metadata["analysis_job_id"])

    started = time.perf_counter()

    with file_path.open("rb") as file:
        response = httpx.post(
            f"{base_url.rstrip('/')}/api/v1/analyze",
            files={
                "file": (
                    file_path.name,
                    file,
                    media_type,
                )
            },
            data={
                "metadata": json.dumps(metadata)
            },
            timeout=190.0,
        )

    elapsed = time.perf_counter() - started

    print("HTTP 상태:", response.status_code)
    print(f"전체 요청 시간: {elapsed:.2f}초")

    if response.status_code != 200:
        print("FAIL: HTTP 요청 오류")
        return False

    result = response.json()

    print("분석 상태:", result.get("status"))
    print("계약 버전:", result.get("contract_schema_version"))
    print("결과 버전:", result.get("result_schema_version"))

    schema_valid = validate_response(result)

    context = result.get("request_context", {})

    context_valid = all(
        context.get(key) == metadata[key]
        for key in ("analysis_job_id", "attempt_id")
    )

    print(
        "요청 ID 검증:",
        "PASS" if context_valid else "FAIL",
    )

    time_valid = elapsed <= 180

    print(
        "180초 이내 응답:",
        "PASS" if time_valid else "FAIL",
    )

    if result.get("status") == "success":
        fields = result["analysis_result"]["fields"]

        total_items = 0
        review_count = 0
        not_found_count = 0
        print("\n[문서 표시 정보]")
        print("문서 제목:", result.get("document_title"))

        statistics = result.get(
            "execution_metadata", {}
        ).get("document_statistics", {})

        for key in (
            "page_count",
            "table_count",
            "paragraph_count",
            "ocr_page_count",
        ):
            print(f"{key}: {statistics.get(key)}")
        print("\n[필드별 분석 결과]")

        for field_name, items in fields.items():
            reviews = sum(
                item.get("review_required") is True
                for item in items
            )

            missing = sum(
                item.get("item_status") == "not_found"
                for item in items
            )

            total_items += len(items)
            review_count += reviews
            not_found_count += missing

            print(
                f"{field_name}: "
                f"{len(items)}개 / "
                f"검토 필요 {reviews}개 / "
                f"미기재 {missing}개"
            )

        print("\n전체 항목:", total_items)
        print("검토 필요:", review_count)
        print("정보 미기재:", not_found_count)

    elif result.get("status") == "failure":
        error = result.get("error", {})

        print("오류 코드:", error.get("code"))
        print("실패 단계:", error.get("failed_stage"))
        print("재시도 가능:", error.get("retryable"))
        print("재업로드 필요:", error.get("requires_reupload"))

    execution = result.get("execution_metadata", {})

    print("\n[운영 성능 측정]")
    print("파일 크기(bytes):", file_path.stat().st_size)
    print("AI 전체 실행 시간(ms):", execution.get("total_duration_ms"))
    print("Gemini 모델:", execution.get("gemini_model_id"))
    print("Gemini 호출 횟수:", execution.get("inference_call_count"))
    print("입력 토큰:", execution.get("input_tokens"))
    print("사용량 측정 상태:", execution.get("usage_status"))

    print("\n[단계별 처리시간]")

    for stage, metrics in execution.get("stage_durations", {}).items():
        print(
            f"{stage}: "
            f"{metrics.get('duration_ms', 0)}ms / "
            f"{metrics.get('status')}"
        )

    print("\n※ 출력 토큰 및 예상 비용은 AI 서버 내부 로그에서 확인합니다.")

    passed = schema_valid and context_valid and time_valid

    print(
        "\nAPI 계약 검증:",
        "PASS" if passed else "FAIL",
    )

    return passed


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("files", nargs="+")
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8001",
    )

    args = parser.parse_args()

    results = []

    for filename in args.files:
        try:
            passed = check_document(
                Path(filename),
                args.base_url,
            )
        except Exception as exc:
            print("테스트 실행 오류:", type(exc).__name__)
            passed = False

        results.append(passed)

    print("\n" + "=" * 60)
    print("전체 테스트:", len(results))
    print("계약 검증 통과:", sum(results))
    print("계약 검증 실패:", len(results) - sum(results))

    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    main()