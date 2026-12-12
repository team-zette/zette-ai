import pytest

from extraction.date_context import labeled_date


@pytest.mark.parametrize(("text", "expected"), [
    ("활동 기간: 2027년 1월 1일 ~ 12월 31일", ("activity", True)),
    ("활동 기간: 2027년 1월 1일 ~ 12월 31일 (예정)", ("activity", True)),
    ("사업 기간: 2027년 1월 1일 ~ 12월 31일(예정)", ("activity", True)),
    ("교육 기간: 2027년 1월 1일 ~ 2월 28일 (잠정)", ("activity", True)),
    ("운영 기간: 2027년 1월 1일 ~ 2월 28일 （예정）", ("activity", True)),
    ("신청 기간: 2027년 1월 1일 ~ 1월 15일", ("application", True)),
    ("신청 기간: 2027년 1월 1일 ~ 1월 15일 (예정)", ("application", True)),
    ("활동 기간: 2027년 1월 1일 ~ 12월 31일 이후 별도 안내", (None, False)),
    ("활동 기간: 2027년 1월 1일 ~ 12월 31일 (예정) 서류 제출", (None, False)),
    ("활동 기간: 2027년 1월 1일 ~ 12월 31일 (변경 가능)", (None, False)),
])
def test_schedule_label_with_trailing_qualifier(text, expected):
    assert labeled_date(text) == expected
