import unittest
from unittest.mock import patch, MagicMock

from google.genai import errors

from ai import gemini_extractor as extractor


class TestGeminiAPIErrors(unittest.TestCase):

    def run_with_error(self, simulated_error):
        """실제 API 호출 없이 오류 상황을 재현한다."""

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = simulated_error

        with (
            patch.object(extractor.genai, "Client", return_value=mock_client),
            patch.object(extractor.time, "sleep"),
        ):
            with self.assertRaises(RuntimeError) as context:
                extractor.extract_information(
                    document_input={
                        "paragraphs": [
                            {
                                "paragraph_index": 0,
                                "text": "테스트 문서입니다.",
                            }
                        ]
                    },
                    system_instruction="API 오류 처리 모의 테스트",
                    example_id="mock_error_test",
                )

        return str(context.exception), mock_client

    def test_server_error(self):
        error = errors.ServerError(
            code=503,
            response_json={"error": {"message": "Service unavailable"}},
        )

        message, client = self.run_with_error(error)

        self.assertIn("3회 시도", message)
        self.assertEqual(
            client.models.generate_content.call_count,
            3,
        )

        print("PASS: 서버 오류 3회 재시도")

    def test_quota_error(self):
        error = errors.ClientError(
            code=429,
            response_json={"error": {"message": "Quota exceeded"}},
        )

        message, client = self.run_with_error(error)

        self.assertIn("사용량 제한(429)", message)
        self.assertEqual(
            client.models.generate_content.call_count,
            1,
        )

        print("PASS: 사용량 초과 오류 처리")

    def test_timeout_error(self):
        message, client = self.run_with_error(
            TimeoutError("Request timed out")
        )

        self.assertIn("시간이 초과", message)
        self.assertEqual(
            client.models.generate_content.call_count,
            1,
        )

        print("PASS: 시간초과 오류 처리")


if __name__ == "__main__":
    unittest.main(verbosity=2)