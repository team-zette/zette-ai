"""원문·로컬 경로가 운영 메시지에 노출되지 않는지 확인한다."""

from __future__ import annotations

import pytest

from ai import gemini_extractor
from ai.extraction_errors import OutputValidationError


def test_debug_directory_alone_does_not_store_general_service_response(monkeypatch, tmp_path, capsys):
    debug_dir = tmp_path / "private-debug-output"
    monkeypatch.setenv("GEMINI_DEBUG_DIR", str(debug_dir))
    response = "비공개 원문 문장과 010-1234-5678"
    saved = gemini_extractor.save_debug_response(response, "safe", "validation")
    output = capsys.readouterr().out

    assert saved is None
    assert not debug_dir.exists()
    assert output == ""


def test_approved_synthetic_storage_does_not_echo_path_or_model_response(monkeypatch, tmp_path, capsys):
    debug_dir = tmp_path / "private-debug-output"
    monkeypatch.setenv("GEMINI_DEBUG_DIR", str(debug_dir))
    response = "합성 응답"
    saved = gemini_extractor.save_debug_response(
        response,
        "safe",
        "validation",
        artifact_scope="synthetic_development",
    )
    output = capsys.readouterr().out

    assert saved is not None and saved.read_text(encoding="utf-8") == response
    assert str(debug_dir) not in output
    assert response not in output


def test_general_extraction_error_does_not_open_debug_storage(monkeypatch, tmp_path):
    debug_dir = tmp_path / "private-debug-output"
    monkeypatch.setenv("GEMINI_DEBUG_DIR", str(debug_dir))

    class InvalidJsonResponse:
        text = "{invalid-json"

    with pytest.raises(OutputValidationError):
        gemini_extractor._process_response(
            InvalidJsonResponse(),
            document_input={"document_complete": True, "paragraphs": []},
            example_id="general-service",
        )

    assert not debug_dir.exists()


def test_success_debug_message_does_not_echo_storage_path(monkeypatch, tmp_path, capsys):
    debug_dir = tmp_path / "private-debug-output"
    monkeypatch.setenv("GEMINI_DEBUG_DIR", str(debug_dir))
    saved = gemini_extractor.save_success_output(
        {"synthetic": "value"},
        "safe",
        artifact_scope="synthetic_development",
    )
    output = capsys.readouterr().out

    assert saved is not None and saved.is_file()
    assert str(debug_dir) not in output
