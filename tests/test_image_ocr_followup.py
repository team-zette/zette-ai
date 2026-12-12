import pytest

from ai.document_title import extract_document_title
from ai.extraction_normalizer import _needs_image_condition_review
from parser.ocr_layout import Line
from parser.ocr_regions import choose_region_line, condition_continuation


def line(text, box, confidence=93):
    return Line(text, box, confidence, (1, 1))


def test_score_qualifier_keeps_stacked_text_and_source_region():
    threshold = line("평균 평점 3.2 이상", (20, 80, 220, 100))
    qualifier = line("(4.3 만점 기준)", (25, 101, 145, 120))
    other_column = line("(5.0 만점 기준)", (245, 103, 350, 122))
    combined = condition_continuation(threshold, [threshold, qualifier, other_column])
    assert combined.text == threshold.text + "\n" + qualifier.text
    assert combined.bbox == (20, 80, 220, 120)
    assert condition_continuation(threshold, [qualifier], [qualifier]) is None


@pytest.mark.parametrize("qualifier", [
    line("접수 기한 (4.3 만점 기준)", (25, 101, 170, 120)),
    line("(4.3 만점 기준)", (245, 101, 345, 120)),
    line("(4.3 만점 기준)", (25, 145, 145, 165)),
    line("(4.3 만점 기준", (25, 101, 145, 120)),
    line("(4.3 만점 기준)", (25, 101, 145, 120), confidence=65),
])
def test_unrelated_or_unverified_qualifier_is_not_combined(qualifier):
    threshold = line("평균 평점 3.2 이상", (20, 80, 220, 100))
    assert condition_continuation(threshold, [qualifier]) is None


def test_prose_retry_requires_preserved_context_even_if_another_row_is_more_confident():
    original = line("봉사활동을 하며 ae", (20, 70, 180, 115), confidence=80)
    correct = line("봉사활동을 하며 협력", (22, 74, 181, 100), confidence=91)
    adjacent = line("생활 계획을 세운 학생", (22, 96, 185, 119), confidence=99)
    assert choose_region_line(original, [correct, adjacent], "prose") == (correct, None)
    assert choose_region_line(original, [adjacent], "prose") == (original, None)


def test_title_retry_does_not_replace_an_established_number():
    original = line("! 2030 장학 지원 모집", (20, 40, 240, 95), confidence=80)
    correct = line("미래 2030 장학 지원 모집", (16, 45, 242, 93))
    unrelated = line("미래 2031 장학 지원 모집", (16, 45, 242, 93))
    assert choose_region_line(original, [correct], "title") == (correct, None)
    assert choose_region_line(original, [unrelated], "title") == (original, None)
    document = {"file_type": "image", "elements": [{"kind": "paragraph", "text": original.text}]}
    assert extract_document_title(document) is None


@pytest.mark.parametrize(("quote", "condition", "review"), [
    ("평점 3.2 이상", None, True),
    ("평점 3.2 이상\n(4.3 만점 기준)", None, True),
    ("평점 3.2 이상\n(4.3 만점 기준)", "4.3 만점 기준", False),
    ("평점 3.2 이상\n(4.3 만점 기준", "4.3 만점 기준", True),
])
def test_review_checks_score_scale_in_quote_and_normalization(quote, condition, review):
    context = quote if "\n" in quote else quote + "\n(4.3 만점 기준)"
    value = {"attribute": "평점", "comparator": "at_least", "value": "3.2", "condition": condition}
    assert _needs_image_condition_review(
        "eligibility_conditions", {"locator_type": "image_region"}, value, quote, context,
    ) is review


@pytest.mark.parametrize(("quote", "review"), [
    ("학과 활동을 하며 ae\n계획을 세운 학생", True),
    ("활동을 하며 AI 연구를 진행한 학생", False),
    ("영어 자격증 및 TOEIC", False),
    ("최대 10 kg", False),
])
def test_review_preserves_legitimate_english_abbreviations(quote, review):
    assert _needs_image_condition_review(
        "eligibility_conditions", {"locator_type": "image_region"}, {}, quote, quote,
    ) is review
