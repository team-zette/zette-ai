import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx2
from google.genai import errors

from ai import gemini_extractor as extractor
from ai.extraction_errors import ExecutionTimeoutError, InferenceError
from ai.extraction_errors import ExecutionTimeoutError, InferenceError, OutputValidationError

class TestGeminiAPIErrors(unittest.TestCase):

    def run_with_error(self, simulated_error):
        """실제 API 호출 없이 오류 상황을 재현하고 변환된 예외를 반환한다."""
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = simulated_error

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}),
            patch.object(extractor.genai, "Client", return_value=mock_client),
            patch.object(extractor.time, "sleep"),
        ):
            with self.assertRaises(RuntimeError) as context:
                extractor.extract_information(
                    document_input={
                        "paragraphs": [
                            {"paragraph_index": 0, "text": "테스트 문서입니다."}
                        ]
                    },
                    system_instruction="API 오류 처리 모의 테스트",
                    example_id="mock_error_test",
                )

        return context.exception, mock_client

    def assert_error(self, exc, error_class, code, reason):
        self.assertIsInstance(exc, error_class)
        self.assertEqual(exc.code, code)
        self.assertEqual(exc.reason, reason)

    def test_sdk_transport_errors_registered(self):
        """설치된 SDK의 전송 오류 타입이 처리 대상에 포함되어 있어야 한다."""
        self.assertTrue(issubclass(httpx2.ReadTimeout, extractor._TIMEOUT_ERRORS))
        self.assertTrue(issubclass(httpx2.ConnectError, extractor._TRANSPORT_ERRORS))
        print("PASS: httpx2 전송 오류 타입 등록")

    def test_server_error(self):
        exc, client = self.run_with_error(
            errors.ServerError(
                code=503,
                response_json={"error": {"message": "Service unavailable"}},
            )
        )
        self.assert_error(exc, InferenceError, "INFERENCE_FAILED", "SERVER_ERROR")
        self.assertEqual(client.models.generate_content.call_count, 3)
        print("PASS: 서버 오류 3회 재시도")

    def test_retry_uses_per_request_return_margin(self):
        exc = errors.ServerError(
            code=503,
            response_json={"error": {"message": "Service unavailable"}},
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = exc

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}),
            patch.object(extractor.genai, "Client", return_value=mock_client),
            patch.object(extractor, "_seconds_left", return_value=2.5),
            patch.object(extractor.time, "sleep") as sleep,
        ):
            with self.assertRaises(ExecutionTimeoutError) as context:
                extractor.extract_information(
                    document_input={"paragraphs": [{"paragraph_index": 0, "text": "테스트"}]},
                    system_instruction="재시도 여유 시간 테스트",
                    return_margin_sec=2,
                )

        self.assertEqual(context.exception.reason, "DEADLINE_EXCEEDED")
        sleep.assert_not_called()

    def test_quota_error(self):
        exc, client = self.run_with_error(
            errors.ClientError(
                code=429,
                response_json={"error": {"message": "Quota exceeded"}},
            )
        )
        self.assert_error(exc, InferenceError, "INFERENCE_FAILED", "RATE_LIMITED")
        self.assertEqual(client.models.generate_content.call_count, 1)
        print("PASS: 사용량 초과 오류 처리")

    def test_builtin_timeout_error(self):
        exc, client = self.run_with_error(TimeoutError("Request timed out"))
        self.assert_error(exc, ExecutionTimeoutError, "EXECUTION_TIMEOUT", "CALL_TIMEOUT")
        self.assertEqual(client.models.generate_content.call_count, 1)
        print("PASS: 내장 TimeoutError 처리")

    def test_httpx2_read_timeout(self):
        """리뷰 #7: SDK의 전송 타임아웃이 EXECUTION_TIMEOUT으로 변환되어야 한다."""
        exc, client = self.run_with_error(httpx2.ReadTimeout("Read timed out"))
        self.assert_error(exc, ExecutionTimeoutError, "EXECUTION_TIMEOUT", "CALL_TIMEOUT")
        self.assertEqual(client.models.generate_content.call_count, 1)
        print("PASS: httpx2.ReadTimeout → EXECUTION_TIMEOUT")

    def test_httpx2_connect_error(self):
        """리뷰 #7: SDK의 연결 오류가 INFERENCE_FAILED로 변환되어야 한다."""
        exc, client = self.run_with_error(httpx2.ConnectError("Connection failed"))
        self.assert_error(exc, InferenceError, "INFERENCE_FAILED", "NETWORK_ERROR")
        self.assertEqual(client.models.generate_content.call_count, 1)
        print("PASS: httpx2.ConnectError → INFERENCE_FAILED")
class TestNonObjectResponse(unittest.TestCase):
    """리뷰 #6: 최상위 값이 객체가 아닌 JSON 응답은 OUTPUT_VALIDATION_FAILED로 처리한다."""

    def assert_rejected(self, response_text):
        response = MagicMock()
        response.text = response_text

        # 디버그 파일 저장은 이 테스트의 관심사가 아니므로 막는다.
        with patch.object(extractor, "save_debug_response"):
            with self.assertRaises(OutputValidationError) as context:
                extractor._process_response(
                    response,
                    document_input={"document_complete": True, "paragraphs": []},
                    example_id="non_object_test",
                )

        exc = context.exception
        self.assertEqual(exc.code, "OUTPUT_VALIDATION_FAILED")
        self.assertEqual(exc.reason, "OUTPUT_VALIDATION_FAILED")

    def test_empty_array_response(self):
        self.assert_rejected("[]")
        print("PASS: [] 응답 → OUTPUT_VALIDATION_FAILED")

    def test_null_response(self):
        self.assert_rejected("null")
        print("PASS: null 응답 → OUTPUT_VALIDATION_FAILED")

    def test_scalar_response(self):
        self.assert_rejected('"승인 완료"')
        print("PASS: 문자열 응답 → OUTPUT_VALIDATION_FAILED")

    def test_validation_failure_preserves_retry_count_and_partial_usage(self):
        response = SimpleNamespace(
            text="[]",
            usage_metadata=SimpleNamespace(
                prompt_token_count=12,
                candidates_token_count=2,
                thoughts_token_count=0,
                total_token_count=14,
            ),
        )
        client = MagicMock()
        client.models.generate_content.side_effect = [
            errors.ServerError(
                code=503,
                response_json={"error": {"message": "Service unavailable"}},
            ),
            response,
        ]
        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}),
            patch.object(extractor.genai, "Client", return_value=client),
            patch.object(extractor.time, "sleep"),
            patch.object(extractor, "save_debug_response"),
        ):
            with self.assertRaises(OutputValidationError) as context:
                extractor.extract_information_with_metadata(
                    {"paragraphs": [{"paragraph_index": 0, "text": "synthetic"}]},
                    "synthetic",
                )

        self.assertEqual(client.models.generate_content.call_count, 2)
        self.assertEqual(context.exception.inference_metadata["attempts"], 2)
        self.assertEqual(context.exception.inference_metadata["usage_status"], "partial")
        self.assertEqual(context.exception.inference_metadata["usage"]["input_tokens"], 12)
        self.assertNotIn("[]", str(context.exception))

    def test_validation_failure_with_missing_usage_keeps_tokens_unknown(self):
        response = SimpleNamespace(
            text="[]",
            usage_metadata=SimpleNamespace(
                prompt_token_count=None,
                candidates_token_count=2,
                thoughts_token_count=0,
                total_token_count=2,
            ),
        )
        client = MagicMock()
        client.models.generate_content.return_value = response
        with (
            patch.dict(os.environ, {
                "GEMINI_API_KEY": "test-key",
                "GEMINI_PRICE_INPUT_PER_M": "1.0",
                "GEMINI_PRICE_OUTPUT_PER_M": "1.0",
            }),
            patch.object(extractor.genai, "Client", return_value=client),
            patch.object(extractor, "save_debug_response"),
        ):
            with self.assertRaises(OutputValidationError) as context:
                extractor.extract_information_with_metadata(
                    {"paragraphs": [{"paragraph_index": 0, "text": "synthetic"}]},
                    "synthetic",
                )

        metadata = context.exception.inference_metadata
        self.assertEqual(metadata["attempts"], 1)
        self.assertEqual(metadata["usage_status"], "not_available")
        self.assertNotIn("input_tokens", metadata["usage"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
