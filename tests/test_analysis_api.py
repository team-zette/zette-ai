
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from api.app import app
import api.service as service
import pytest
from io import BytesIO
from zipfile import ZipFile

import socket
import threading

import httpx
import uvicorn

client = TestClient(app)
TEST_FILE = b"%PDF-1.4 mock test document"


def make_metadata(**overrides):
    now = datetime.now(timezone.utc)

    metadata = {
        "analysis_job_id": "test-job-001",
        "attempt_id": "attempt-001",
        "requested_at": now.isoformat(),
        "result_schema_version": "1.0.0",
        "language": "ko",
        "timezone": "Asia/Seoul",
        "deadline_at": (
            now + timedelta(minutes=3)
        ).isoformat(),
    }

    metadata.update(overrides)
    return metadata


def send_request(
    metadata=None,
    filename="sample.pdf",
    content=TEST_FILE,
):
    if metadata is None:
        metadata = make_metadata()

    return client.post(
        "/api/v1/analyze",
        files={
            "file": (
                filename,
                content,
                "application/pdf",
            )
        },
        data={
            "metadata": json.dumps(metadata)
        },
    )


# 1. 서버 상태 확인
def test_health_check():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


# 2. 정상 분석 결과 및 임시 파일 삭제
def test_analysis_success(monkeypatch):
    captured = {}

    def fake_execute(**kwargs):
        captured.update(kwargs)

        path = Path(kwargs["file_path"])

        assert kwargs["deployed_contract_enabled"] is True
        assert kwargs["current_contract_enabled"] is False
        assert kwargs["hybrid"] is True

        assert path.exists()
        assert path.read_bytes() == TEST_FILE

        return {
            "contract_schema_version": "0.1.2",
            "result_schema_version": "1.0.0",
            "status": "success",
            "request_context": kwargs["request_context"],
            "file": kwargs["file_metadata"],
        }

    monkeypatch.setattr(
        service,
        "execute_document_analysis",
        fake_execute,
    )

    metadata = make_metadata()
    response = send_request(metadata)

    assert response.status_code == 200

    body = response.json()

    assert body["status"] == "success"
    assert body["contract_schema_version"] == "0.1.2"
    assert body["result_schema_version"] == "1.0.0"

    assert (
        body["request_context"]["analysis_job_id"]
        == metadata["analysis_job_id"]
    )

    assert (
        body["request_context"]["attempt_id"]
        == metadata["attempt_id"]
    )

    assert body["file"]["original_filename"] == "sample.pdf"

    assert body["file"]["sha256"] == (
        hashlib.sha256(TEST_FILE).hexdigest()
    )

    assert captured["hybrid"] is True
    assert captured["current_contract_enabled"] is False

    assert captured["deadline_at"] == (
        datetime.fromisoformat(metadata["deadline_at"])
    )

    path = Path(captured["file_path"])

    assert not path.exists()
    assert not path.parent.exists()


# 3. AI 분석 실패 응답
def test_analysis_failure(monkeypatch):
    captured = {}

    def fake_execute(**kwargs):
        captured.update(kwargs)

        return {
            "contract_schema_version": "0.1.2",
            "result_schema_version": "1.0.0",
            "status": "failure",
            "request_context": kwargs["request_context"],
            "error": {
                "code": "INFERENCE_FAILED",
                "retryable": True,
            },
        }

    monkeypatch.setattr(
        service,
        "execute_document_analysis",
        fake_execute,
    )

    response = send_request()

    assert response.status_code == 200
    assert response.json()["status"] == "failure"

    assert (
        response.json()["error"]["code"]
        == "INFERENCE_FAILED"
    )

    assert response.json()["error"]["retryable"] is True

    path = Path(captured["file_path"])

    assert not path.exists()
    assert not path.parent.exists()


# 4. 지원하지 않는 파일 형식
def test_unsupported_file_extension():
    response = send_request(filename="sample.txt")

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"


# 5. 빈 파일
def test_empty_file():
    response = send_request(content=b"")

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"


# 6. 파일 크기 제한 초과
def test_file_size_limit(monkeypatch):
    monkeypatch.setattr(service, "MAX_FILE_SIZE", 10)

    response = send_request(content=b"x" * 11)

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"


# 7. 잘못된 metadata JSON
def test_invalid_metadata_json():
    response = client.post(
        "/api/v1/analyze",
        files={
            "file": (
                "sample.pdf",
                TEST_FILE,
                "application/pdf",
            )
        },
        data={"metadata": "invalid-json"},
    )

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"


# 8. 요청 ID 누락
def test_missing_job_id():
    metadata = make_metadata()
    metadata.pop("analysis_job_id")

    response = send_request(metadata)

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"


# 9. 지원하지 않는 결과 스키마 버전
def test_invalid_schema_version():
    response = send_request(
        make_metadata(result_schema_version="1.1.0")
    )

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"


# 10. deadline_at 누락
def test_missing_deadline():
    metadata = make_metadata()
    metadata.pop("deadline_at")

    response = send_request(metadata)

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"


# 11. 시간대 정보가 없는 deadline_at
def test_deadline_without_timezone():
    response = send_request(
        make_metadata(
            deadline_at="2027-01-01T12:00:00"
        )
    )

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"


# 12. 파일 누락
def test_missing_file():
    response = client.post(
        "/api/v1/analyze",
        data={
            "metadata": json.dumps(make_metadata())
        },
    )

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"


# 13. metadata 누락
def test_missing_metadata():
    response = client.post(
        "/api/v1/analyze",
        files={
            "file": (
                "sample.pdf",
                TEST_FILE,
                "application/pdf",
            )
        },
    )

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"


# 14. 예상하지 못한 내부 오류 및 임시 파일 삭제
def test_internal_error_cleanup(monkeypatch):
    captured = {}

    def fake_execute(**kwargs):
        captured.update(kwargs)
        raise RuntimeError("PRIVATE_TEST_ERROR")

    monkeypatch.setattr(
        service,
        "execute_document_analysis",
        fake_execute,
    )

    response = send_request()

    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"

    assert "PRIVATE_TEST_ERROR" not in response.text

    path = Path(captured["file_path"])

    assert not path.exists()
    assert not path.parent.exists()

# 15. 재시도 요청의 ID 및 마감 시간 유지 검증
def test_retry_request_context(monkeypatch):
    calls = []

    def fake_execute(**kwargs):
        calls.append(kwargs)

        return {
            "contract_schema_version": "0.1.2",
            "result_schema_version": "1.0.0",
            "status": "success",
            "request_context": kwargs["request_context"],
        }

    monkeypatch.setattr(
        service,
        "execute_document_analysis",
        fake_execute,
    )

    first_metadata = make_metadata()

    retry_metadata = {
        **first_metadata,
        "attempt_id": "attempt-002",
    }

    first_response = send_request(first_metadata)
    retry_response = send_request(retry_metadata)

    assert first_response.status_code == 200
    assert retry_response.status_code == 200

    assert len(calls) == 2

    first_context = calls[0]["request_context"]
    retry_context = calls[1]["request_context"]

    assert (
        first_context["analysis_job_id"]
        == retry_context["analysis_job_id"]
    )

    assert first_context["attempt_id"] == "attempt-001"
    assert retry_context["attempt_id"] == "attempt-002"

    assert (
        calls[0]["deadline_at"]
        == calls[1]["deadline_at"]
    )

    assert (
        retry_response.json()["request_context"]["attempt_id"]
        == "attempt-002"
    )

    for call in calls:
        assert not Path(call["file_path"]).exists()

# 16. 이미 만료된 deadline 요청 검증
def test_expired_deadline(monkeypatch):
    from ai import analysis_execution

    captured = {}

    original_execute = service.execute_document_analysis

    def forbidden_parse(*args, **kwargs):
        raise AssertionError(
            "마감 시간 이후 파서를 실행하면 안 됩니다."
        )

    def tracked_execute(**kwargs):
        captured.update(kwargs)
        return original_execute(**kwargs)

    monkeypatch.setattr(
        analysis_execution,
        "parse_document",
        forbidden_parse,
    )

    monkeypatch.setattr(
        service,
        "execute_document_analysis",
        tracked_execute,
    )

    now = datetime.now(timezone.utc)

    metadata = make_metadata(
        requested_at=(
            now - timedelta(minutes=5)
        ).isoformat(),
        deadline_at=(
            now - timedelta(minutes=2)
        ).isoformat(),
    )

    response = send_request(metadata)

    assert response.status_code == 200

    body = response.json()

    assert body["status"] == "failure"
    assert body["error"]["code"] == "EXECUTION_TIMEOUT"
    assert body["error"]["failed_stage"] == "input_validation"
    assert body["error"]["requires_reupload"] is False

    assert (
        body["execution_metadata"]["inference_call_count"]
        == 0
    )

    assert "analysis_result" not in body

    assert (
        body["request_context"]["analysis_job_id"]
        == metadata["analysis_job_id"]
    )

    path = Path(captured["file_path"])

    assert not path.exists()
    assert not path.parent.exists()
# 17. 실제 파일 형식과 확장자 불일치 검증
@pytest.mark.parametrize(
    "filename, content",
    [
        ("fake.pdf", b"This is a text file."),
        ("fake.png", b"%PDF-1.4 fake image"),
        ("fake.jpg", b"\x89PNG\r\n\x1a\n"),
        ("fake.jpeg", b"This is not a JPEG."),
        ("fake.hwp", b"This is not an HWP."),
        ("fake.docx", b"This is not a DOCX."),
    ],
)
def test_file_format_mismatch(
    monkeypatch,
    filename,
    content,
):
    def forbidden_execute(**kwargs):
        pytest.fail(
            "잘못된 파일 형식은 AI 분석을 실행하면 안 됩니다."
        )

    monkeypatch.setattr(
        service,
        "execute_document_analysis",
        forbidden_execute,
    )

    response = send_request(
        filename=filename,
        content=content,
    )

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"

# 18. 일반 ZIP 파일의 DOCX 위조 검증
def test_zip_disguised_as_docx(monkeypatch):
    buffer = BytesIO()

    with ZipFile(buffer, "w") as archive:
        archive.writestr(
            "sample.txt",
            "This is a normal ZIP file.",
        )

    def forbidden_execute(**kwargs):
        pytest.fail(
            "일반 ZIP 파일은 AI 분석을 실행하면 안 됩니다."
        )

    monkeypatch.setattr(
        service,
        "execute_document_analysis",
        forbidden_execute,
    )

    response = send_request(
        filename="fake.docx",
        content=buffer.getvalue(),
    )

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"
# 19. HTTP 클라이언트 Timeout 이후 작업 및 임시 파일 관리
def test_http_timeout_and_temp_file_cleanup(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    captured = {}

    def fake_execute(**kwargs):
        path = Path(kwargs["file_path"])
        captured["path"] = path

        started.set()

        try:
            if not release.wait(timeout=10):
                raise RuntimeError("Test wait timeout")

            assert path.exists()

            return {
                "status": "success",
                "request_context": kwargs["request_context"],
            }

        finally:
            finished.set()

    monkeypatch.setattr(
        service,
        "execute_document_analysis",
        fake_execute,
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        lifespan="off",
    )

    server = uvicorn.Server(config)

    thread = threading.Thread(
        target=server.run,
        kwargs={"sockets": [sock]},
        daemon=True,
    )

    thread.start()

    from time import monotonic, sleep

    try:
        limit = monotonic() + 5

        while not server.started:
            if monotonic() >= limit:
                pytest.fail("테스트 서버 실행 실패")
            sleep(0.02)

        with pytest.raises(httpx.ReadTimeout):
            httpx.post(
                f"http://127.0.0.1:{port}/api/v1/analyze",
                files={
                    "file": (
                        "sample.pdf",
                        TEST_FILE,
                        "application/pdf",
                    )
                },
                data={
                    "metadata": json.dumps(make_metadata())
                },
                timeout=1.0,
            )

        assert started.is_set()
        assert not finished.is_set()

        path = captured["path"]

        # HTTP Timeout 이후에도 실행 중인 작업의 파일 유지
        assert path.exists()

        release.set()

        assert finished.wait(timeout=5)

        # 작업 종료 이후 임시 파일 정리 확인
        limit = monotonic() + 5

        while path.parent.exists():
            if monotonic() >= limit:
                pytest.fail("임시 파일 정리 실패")
            sleep(0.02)

        assert not path.exists()
        assert not path.parent.exists()

    finally:
        release.set()
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
# 20. 파일 크기 초과 시 임시 디렉터리 정리
def test_oversized_upload_cleanup(monkeypatch):
    captured = {}
    original_save = service.save_uploaded_file

    async def tracked_save(file, temp_dir):
        captured["temp_dir"] = Path(temp_dir)
        return await original_save(file, temp_dir)

    monkeypatch.setattr(
        service,
        "save_uploaded_file",
        tracked_save,
    )
    monkeypatch.setattr(service, "MAX_FILE_SIZE", 10)
    monkeypatch.setattr(service, "CHUNK_SIZE", 5)

    response = send_request(content=b"%PDF-1.4xxx")

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_REJECTED"
    assert not captured["temp_dir"].exists()


# 21. 분석 타임아웃 실패 응답 시 임시 파일 정리
def test_execution_timeout_cleanup(monkeypatch):
    captured = {}

    def fake_execute(**kwargs):
        captured.update(kwargs)

        assert Path(kwargs["file_path"]).exists()

        return {
            "contract_schema_version": "0.1.2",
            "result_schema_version": "1.0.0",
            "status": "failure",
            "request_context": kwargs["request_context"],
            "error": {
                "code": "EXECUTION_TIMEOUT",
                "retryable": False,
            },
        }

    monkeypatch.setattr(
        service,
        "execute_document_analysis",
        fake_execute,
    )

    response = send_request()

    assert response.status_code == 200
    assert response.json()["status"] == "failure"
    assert response.json()["error"]["code"] == "EXECUTION_TIMEOUT"

    path = Path(captured["file_path"])

    assert not path.exists()
    assert not path.parent.exists()