import os
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx2
from google.genai import errors

from ai import gemini_extractor as extractor
from ai.extraction_errors import EvidenceDiagnostic, ExecutionTimeoutError, InferenceError, OutputValidationError
from extraction import ExtractionInputConfig, PreprocessingMode, adapt_extraction_input
from preprocessing import build_common_document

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

def _response(text, usage=True):
    return SimpleNamespace(text=text, usage_metadata=SimpleNamespace(
        prompt_token_count=12, candidates_token_count=3, thoughts_token_count=None,
        total_token_count=15,
    ) if usage else None)


def _server_failure():
    return errors.ServerError(code=503, response_json={"error": {"message": "private server payload"}})


class TestBoundedRegeneration(unittest.TestCase):
    def setUp(self):
        self.doc = adapt_extraction_input(build_common_document({
            "status": "success", "file_type": "hwp", "result": {"blocks": [
                {"text": "추천서와 추천서 사본", "location": "Section0/paragraph_1"},
            ]},
        }), document_id="test", config=ExtractionInputConfig(preprocessing_mode=PreprocessingMode.OFF))
        self.empty = json.dumps({"fields": {field: [] for field in extractor.FIELDS}})
        self.events = []
        self.client = MagicMock()
        self.enterContext(patch.dict(os.environ, {"GEMINI_API_KEY": "test-key",
                                                "GEMINI_PRICE_INPUT_PER_M": "1",
                                                "GEMINI_PRICE_OUTPUT_PER_M": "1"}))
        self.enterContext(patch.object(extractor.genai, "Client", return_value=self.client))
        self.enterContext(patch.object(extractor.time, "sleep"))

    def extract(self, *responses, remaining=120):
        self.client.models.generate_content.side_effect = list(responses)
        return extractor.extract_information_with_metadata(
            self.doc, "synthetic", deadline_at=datetime.now(timezone.utc) + timedelta(seconds=remaining),
            hybrid=True, diagnostic_observer=lambda *event: self.events.append(event),
        )

    def test_initial_and_server_retry_success(self):
        for responses, count in [([_response(self.empty)], 1), ([_server_failure(), _response(self.empty)], 2)]:
            with self.subTest(count=count):
                _, data = self.extract(*responses)
                self.assertEqual(data["attempts"], count)
                self.assertEqual(data["internal_retries"], count - 1)
                self.assertEqual(data["retry_counts"], {"server_error": count - 1, "output_regeneration": 0})

    def test_lint_and_item_schema_failures_regenerate(self):
        for reason, diagnostic in [
            ("LINT_FAILED", EvidenceDiagnostic(lint_rule_id="UNKNOWN_DEPENDENCY")),
            ("SCHEMA_MISMATCH", EvidenceDiagnostic(field="periods", item_index=0, schema_rule="type")),
        ]:
            with self.subTest(reason=reason):
                validator = extractor.validate_extraction_result
                results = [OutputValidationError("private model value", reason=reason, diagnostic=diagnostic)]
                def validate(result):
                    if results:
                        raise results.pop()
                    return validator(result)
                with patch.object(extractor, "validate_extraction_result", side_effect=validate):
                    _, data = self.extract(_response(self.empty), _response(self.empty))
                self.assertEqual(data["retry_counts"]["output_regeneration"], 1)
                self.assertEqual(self.events[-2][2].reason, reason)

    def test_ambiguous_quote_regenerates_but_absent_quote_does_not(self):
        def document(quote):
            payload = json.loads(self.empty)
            payload["fields"]["required_documents"] = [{
                "item_status": "present", "source_value": quote, "evidence_quote": quote,
                "paragraph_index": 0, "review_reasons": [],
                "normalized_value": {"name": "추천서", "requiredness": "required"},
            }]
            return _response(json.dumps(payload))

        result, data = self.extract(document("추천서"), document("추천서 사본"))
        self.assertEqual(data["attempts"], 2)
        self.assertEqual(self.events[0][2].reason, "QUOTE_NOT_IN_SOURCE")
        self.assertEqual(self.events[0][2].diagnostic.candidate_count, 2)
        self.assertEqual(result.result["fields"]["required_documents"][0]["evidence_quote"], "추천서 사본")
        self.client.reset_mock()
        with self.assertRaises(OutputValidationError) as failure:
            self.extract(document("존재하지 않는 추천서"))
        self.assertEqual(failure.exception.diagnostic.candidate_count, 0)
        self.assertEqual(self.client.models.generate_content.call_count, 1)
        self.client.reset_mock()
        with self.assertRaises(OutputValidationError) as rejected:
            self.extract(document("추천서"), document("여전히 없는 인용"))
        self.assertEqual(rejected.exception.diagnostic.candidate_count, 0)
        self.assertEqual(self.client.models.generate_content.call_count, 2)

    def test_mixed_retries_and_measured_usage(self):
        _, data = self.extract(_server_failure(), _response("{bad"), _response(self.empty))
        self.assertEqual(data["attempts"], 3)
        self.assertEqual(data["retry_counts"], {"server_error": 1, "output_regeneration": 1})
        self.assertEqual(data["usage_status"], "partial")
        self.assertEqual(data["usage"], {"input_tokens": 24, "output_tokens": 6,
                                       "thinking_tokens": 0, "total_tokens": 30, "estimated_cost_usd": .000030})
        self.assertEqual(data["usage_observed_calls"]["estimated_cost_usd"], 2)
        for state in ("retry_scheduled", "retry_scheduled", "succeeded"):
            self.assertEqual(self.events.pop(0)[0], state)

    def test_safe_json_repair_uses_no_additional_call(self):
        _, data = self.extract(_response(self.empty + "}"))
        self.assertEqual(data["attempts"], 1)
        self.assertEqual(self.events[0][0], "repaired_locally")
        self.assertEqual(self.events[0][2].diagnostic.json_error_offset, len(self.empty))

    def test_invalid_regeneration_and_total_cap(self):
        for responses, attempts in [
            ([_response("{bad", False), _response("{bad", False)], 2),
            ([_server_failure(), _server_failure(), _response("{bad", False)], 3),
        ]:
            with self.subTest(attempts=attempts), self.assertRaises(OutputValidationError) as failure:
                self.extract(*responses)
            self.assertEqual(failure.exception.inference_metadata["attempts"], attempts)
            self.assertEqual(failure.exception.inference_metadata["usage"], {})
            self.assertEqual(self.events[-1][0], "retry_limit")

    def test_insufficient_time_and_expired_deadline(self):
        with self.assertRaises(OutputValidationError) as peak:
            self.extract(_response("{bad"), remaining=12)
        self.assertEqual(peak.exception.inference_metadata["attempts"], 1)
        self.assertEqual(self.events[-1][0], "insufficient_time")
        self.client.reset_mock()
        with self.assertRaises(ExecutionTimeoutError) as expired:
            self.extract(remaining=-1)
        self.assertEqual(expired.exception.inference_metadata["attempts"], 0)
        self.client.models.generate_content.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
