"""공개 합성 표현의 수작업 예상값과 날짜 후보를 대조한다.

실행: python -m unittest discover -s tests -p 'test_date_rules.py' -v
"""

import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from evaluation.validators.validation_helpers import lint_date_value
from extraction.date_rules import extract_date_candidates


ROOT = Path(__file__).resolve().parents[1]


class DateRuleTests(unittest.TestCase):
    def test_synthetic_cases(self) -> None:
        fixture = json.loads(
            (ROOT / "evaluation/examples/date_rule_examples.json").read_text(encoding="utf-8")
        )
        schema = json.loads(
            (ROOT / "evaluation/schemas/answer_key.schema.json").read_text(encoding="utf-8")
        )
        validator = Draft202012Validator(
            {"$ref": "#/$defs/date_normalized", "$defs": schema["$defs"]},
            format_checker=FormatChecker(),
        )
        self.assertEqual(fixture["result_schema_version"], "1.0.0")
        self.assertEqual(len(fixture["cases"]), 63)  # 기존 60건과 괄호형 시간대 3건
        ids = [case["case_id"] for case in fixture["cases"]]
        self.assertEqual(len(ids), len(set(ids)))
        for case in fixture["cases"]:
            with self.subTest(case=case["case_id"]):
                self.assertTrue(case["synthetic"])
                actual = extract_date_candidates(
                    case["text"], timezone_name=case["timezone_name"]
                )
                self.assertEqual([
                    {key: candidate.to_dict()[key] for key in (
                        "source_text", "normalized_value", "review_reasons"
                    )} for candidate in actual
                ], case["expected"])
                previous_end = 0
                spans = set()
                for candidate in actual:
                    self.assertGreaterEqual(candidate.start, previous_end)
                    self.assertNotIn((candidate.start, candidate.end), spans)
                    spans.add((candidate.start, candidate.end))
                    self.assertEqual(case["text"][candidate.start:candidate.end],
                                     candidate.source_text)
                    previous_end = candidate.end
                    self.assertEqual(bool(candidate.review_reasons), bool(candidate.note))
                    if candidate.normalized_value is not None:
                        validator.validate(candidate.normalized_value)
                        self.assertEqual(lint_date_value(
                            case["case_id"], candidate.normalized_value,
                            candidate.review_reasons,
                        ), [])

    def test_timezone_policy_is_explicit(self) -> None:
        with self.assertRaises(ValueError):
            extract_date_candidates("2026-05-01 18:30", timezone_name="UTC")

    def test_unicode_source_offsets(self) -> None:
        text = "📅 접수: 2026-05-01. 발표: 2026-06-01"
        actual = extract_date_candidates(text)
        self.assertEqual(actual[0].start, 6)
        self.assertEqual(actual[1].start, text.index("2026-06-01"))

    def test_full_unsupported_expression_offsets(self) -> None:
        text = "접수 2026-05-01T18:30:00+09:00, 발표 2026-06-01 18:30 EST"
        actual = extract_date_candidates(text, timezone_name="Asia/Seoul")
        self.assertEqual([candidate.source_text for candidate in actual], [
            "2026-05-01T18:30:00+09:00", "2026-06-01 18:30 EST",
        ])
        for candidate in actual:
            self.assertEqual(candidate.start, text.index(candidate.source_text))
            self.assertEqual(candidate.end, candidate.start + len(candidate.source_text))
            self.assertIsNone(candidate.normalized_value)
            self.assertEqual(candidate.review_reasons, ["normalization_uncertain"])
        with_named_zone = "2026-05-01T18:30:00 Europe/London"
        self.assertEqual(
            extract_date_candidates(with_named_zone, timezone_name="Asia/Seoul")[0].source_text,
            with_named_zone,
        )
        partial_anchor = "5월 31일로부터 3일 이내"
        unsupported = extract_date_candidates(partial_anchor)
        self.assertEqual(len(unsupported), 1)
        self.assertEqual(unsupported[0].source_text, partial_anchor)
        self.assertIsNone(unsupported[0].normalized_value)

    def test_parenthesized_foreign_zones_are_preserved_without_kst(self) -> None:
        for zone in ("EST", "PST", "Europe/London"):
            text = f"2026-05-31 18:30 ({zone})"
            candidate = extract_date_candidates(
                text,
                timezone_name="Asia/Seoul",
            )[0]
            self.assertEqual(candidate.source_text, text)
            self.assertEqual((candidate.start, candidate.end), (0, len(text)))
            self.assertIsNone(candidate.normalized_value)
            self.assertEqual(candidate.review_reasons, ["normalization_uncertain"])

    def test_repeated_date_offsets_remain_distinct(self) -> None:
        text = "접수 2026-05-01, 발표 2026-05-01"
        actual = extract_date_candidates(text)
        self.assertEqual([(candidate.start, candidate.end) for candidate in actual], [
            (3, 13), (18, 28),
        ])

    def test_hwp_range_inherits_year_and_accepts_zero_seconds(self) -> None:
        for separator in ('~', '～', '-', '∼', '–'):
            text = f'2026.8.3(월) 10:00 {separator} 8.10(월) 15:00:00'
            with self.subTest(separator=separator):
                candidate, = extract_date_candidates(text, timezone_name='Asia/Seoul')
                self.assertEqual(candidate.source_text, text)
                self.assertEqual(candidate.normalized_value['start_iso'], '2026-08-03T10:00:00+09:00')
                self.assertEqual(candidate.normalized_value['end_iso'], '2026-08-10T15:00:00+09:00')
                self.assertEqual(candidate.review_reasons, [])

    def test_docx_weekday_mismatch_and_postmark_remain_reviewable(self) -> None:
        text = '접수기간: 2026.9.14(월) ～ 10.11(금) * 우편접수 시 접수 마감일 소인분까지 유효'
        candidate, = extract_date_candidates(text)
        self.assertEqual(candidate.review_reasons, ['normalization_uncertain'])
        self.assertIn('날짜와 요일 불일치', candidate.note)
        self.assertIsNone(candidate.normalized_value)

    def test_explicit_seconds_are_preserved_and_invalid_seconds_are_unresolved(self) -> None:
        candidate, = extract_date_candidates('2026.8.10(월) 15:00:30', timezone_name='Asia/Seoul')
        self.assertEqual(candidate.normalized_value['end_iso'], '2026-08-10T15:00:30+09:00')
        invalid, = extract_date_candidates('2026.8.10(월) 15:00:60', timezone_name='Asia/Seoul')
        self.assertIsNone(invalid.normalized_value)
        self.assertTrue(invalid.review_reasons)

    def test_year_elision_does_not_roll_into_next_year_or_cross_obligations(self) -> None:
        candidate, = extract_date_candidates('2026.12.29 ~ 1.5.')
        self.assertIsNone(candidate.normalized_value)
        self.assertTrue(candidate.review_reasons)
        explicit, = extract_date_candidates('2026.12.29 ~ 2027.1.5.')
        self.assertEqual(explicit.normalized_value['end_iso'], '2027-01-05')
        first, second = extract_date_candidates('2026.12.29 접수, 1.5. 발표')
        self.assertEqual(first.normalized_value['end_iso'], '2026-12-29')
        self.assertIsNone(second.normalized_value['end_iso'])


if __name__ == "__main__":
    unittest.main()
