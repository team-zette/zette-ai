import pytest

from time import perf_counter

from PIL import Image, ImageDraw

from extraction.date_rules import extract_date_candidates
from parser.large_image_ocr import refine_large_image
from parser.ocr_layout import Line


def test_korean_hour_range_preserves_both_times_and_source():
    text = "신청기간 2026. 11. 12. ( 목 ) 13 시 ~ 11. 18. (수) 17시"
    candidate, = extract_date_candidates(text, timezone_name="Asia/Seoul")
    assert text[candidate.start:candidate.end] == candidate.source_text
    assert candidate.normalized_value["start_iso"] == "2026-11-12T13:00:00+09:00"
    assert candidate.normalized_value["end_iso"] == "2026-11-18T17:00:00+09:00"


def test_ocr_unit_spaces_preserve_offsets_and_do_not_hide_weekday_conflicts():
    text = "접수 2026 년 12 월 1 일 (화) 13 시 30 분 ~ 12 월 15 일 (화) 17 시"
    candidate, = extract_date_candidates(text, timezone_name="Asia/Seoul")
    assert candidate.source_text == text[candidate.start:candidate.end]
    assert candidate.normalized_value["start_iso"] == "2026-12-01T13:30:00+09:00"
    assert candidate.normalized_value["end_iso"] == "2026-12-15T17:00:00+09:00"
    conflict, = extract_date_candidates(text.replace("(화)", "(월)", 1), timezone_name="Asia/Seoul")
    assert conflict.normalized_value is None
    assert conflict.note == "날짜와 요일 불일치"


def test_ambiguous_dates_and_activity_duration_stay_unresolved():
    inputs = ("2026년 12월 초 ~ 2027년 2월 말",
              "2026.12.31 17시 ~ 1.2 13시", "2026.11.12 13 시경")
    for text in inputs:
        candidates = extract_date_candidates(text, timezone_name="Asia/Seoul")
        assert candidates and not any(
            (candidate.normalized_value or {}).get("end_iso") for candidate in candidates
        )
    assert not extract_date_candidates("지역아동센터 100시간 봉사")
    candidate, = extract_date_candidates("2026.12.31 17시 ~ 2027.1.2 13시", timezone_name="Asia/Seoul")
    assert candidate.normalized_value["end_iso"] == "2027-01-02T13:00:00+09:00"


def test_large_image_pass_is_local_and_remaps_coordinates_without_crossing_column():
    with Image.new("RGB", (2600, 2000), "white") as image:
        ImageDraw.Draw(image).rectangle((100, 530, 400, 565), fill="black")
        original = Line("00시간 봉사 활동", (105, 530, 400, 565), 65, (1, 1))
        neighbor = Line("GPA", (700, 530, 810, 565), 96, (2, 1))

        def ocr(raster, *, psm, timeout_sec):
            assert psm == 7 and 0 < timeout_sec <= 3
            assert raster.width < 500
            return {"text": ["100시간 봉사 활동"], "left": [26], "top": [26],
                    "width": [295], "height": [35], "conf": [90]}

        lines, passes = refine_large_image(
            image, [original, neighbor], ocr, perf_counter() + 3,
            max_pixels=4_000_000, max_passes=6,
        )
        assert passes == 1
        assert lines[0].text == "100시간 봉사 활동"
        assert all(abs(actual - expected) <= 4
                   for actual, expected in zip(lines[0].bbox, original.bbox))
        assert lines[1] == neighbor


def test_colored_link_uses_local_english_profile_and_keeps_surrounding_text():
    with Image.new("RGB", (2600, 2000), "white") as image:
        ImageDraw.Draw(image).rectangle((420, 534, 570, 556), fill="#6622ee")
        original = Line("홈페이지 /? 에서 신청", (300, 530, 600, 565), 42, (1, 1))

        def ocr(raster, *, psm, timeout_sec, lang):
            assert lang == "eng" and psm == 7 and 0 < timeout_sec <= 3
            return {"text": ["www.example.org"], "left": [14], "top": [14],
                    "width": [raster.width - 28], "height": [raster.height - 28], "conf": [90]}

        lines, passes = refine_large_image(
            image, [original], ocr, perf_counter() + 3,
            max_pixels=4_000_000, max_passes=6,
        )
        assert passes == 1
        assert lines[0] == original
        assert lines[1].text == "www.example.org"
        assert lines[1].bbox == (420, 534, 571, 557)


def test_activity_recovery_preserves_mandatory_suffix():
    with Image.new("RGB", (2600, 2000), "white") as image:
        ImageDraw.Draw(image).rectangle(
            (100, 530, 400, 565), fill="black"
        )

        original = Line(
            "00시간 봉사 활동 (필수), 미이수 시 탈락",
            (105, 530, 400, 565), 65, (1, 1),
        )

        def ocr(raster, *, psm, timeout_sec):
            return {
                "text": ["100시간 봉사 활동"],
                "left": [26], "top": [26],
                "width": [295], "height": [35],
                "conf": [90],
            }

        lines, passes = refine_large_image(
            image, [original], ocr, perf_counter() + 3,
            max_pixels=4_000_000, max_passes=6,
        )

        assert passes == 1
        assert lines[0].text == (
            "100시간 봉사 활동 (필수), 미이수 시 탈락"
        )


def test_activity_recovery_does_not_delete_overlapping_condition():
    with Image.new("RGB", (2600, 2000), "white") as image:
        ImageDraw.Draw(image).rectangle(
            (100, 530, 400, 565), fill="black"
        )

        original = Line(
            "00시간 봉사 활동",
            (105, 530, 400, 565), 65, (1, 1),
        )

        condition = Line(
            "(필수), 미이수 시 탈락",
            (300, 530, 390, 565), 92, (1, 2),
        )

        def ocr(raster, *, psm, timeout_sec):
            return {
                "text": ["100시간 봉사 활동"],
                "left": [26], "top": [26],
                "width": [295], "height": [35],
                "conf": [90],
            }

        lines, passes = refine_large_image(
            image, [original, condition],
            ocr, perf_counter() + 3,
            max_pixels=4_000_000, max_passes=6,
        )

        assert passes == 1
        assert lines[0].text == "100시간 봉사 활동"
        assert condition in lines


@pytest.mark.parametrize(
    "scenario,confidence,max_passes,expected_calls,expected_recovery",
    [
        ("missing", 95, 2, 1, True),
        ("existing", 95, 2, 0, False),
        ("blank", 95, 2, 0, False),
        ("missing", 45, 2, 1, False),
        ("missing", 95, 0, 0, False),
    ],
)
def test_small_print_recovery(
    scenario, confidence, max_passes,
    expected_calls, expected_recovery,
):
    with Image.new("RGB", (2400, 3200), "white") as image:
        draw = ImageDraw.Draw(image)

        original = Line(
            "지원 대상 대학생",
            (200, 400, 900, 460),
            95, (1, 1),
        )

        lines = [original]

        if scenario != "blank":
            for x in range(240, 1040, 40):
                draw.rectangle(
                    (x, 2700, x + 17, 2725),
                    fill="black",
                )

        if scenario == "existing":
            lines.append(Line(
                "미제출 시 심사 대상 제외",
                (230, 2690, 1050, 2740),
                95, (2, 1),
            ))

        before = list(lines)
        calls = []

        def ocr(raster, *, psm, timeout_sec):
            calls.append(psm)

            assert psm == 6
            assert timeout_sec > 0
            assert raster.height < 200

            return {
                "text": ["미제출 시 심사 대상 제외"],
                "left": [20],
                "top": [20],
                "width": [raster.width - 40],
                "height": [raster.height - 40],
                "conf": [confidence],
            }

        result, attempts = refine_large_image(
            image, lines, ocr, perf_counter() + 3,
            max_pixels=4_000_000,
            max_passes=max_passes,
        )

        assert attempts == expected_calls
        assert len(calls) == expected_calls
        assert result[:len(before)] == before

        if expected_recovery:
            assert len(result) == len(before) + 1
            recovered = result[-1]
            assert recovered.text == "미제출 시 심사 대상 제외"
            assert 220 <= recovered.bbox[0] < 300
            assert 2680 <= recovered.bbox[1] <= 2730
            assert recovered.bbox[2] <= 1100
            assert recovered.bbox[3] <= 2760
        else:
            assert result == before
