"""ISO 날짜·일시 의미 비교의 타입 및 시간대 경계 테스트."""

from ai.date_value_utils import canonical_iso, iso_equal


def test_aware_datetimes_with_different_offsets_compare_by_instant():
    assert iso_equal(
        "2027-05-10T17:00:00+09:00",
        "2027-05-10T08:00:00Z",
    )


def test_date_naive_datetime_and_aware_datetime_remain_distinct_kinds():
    assert canonical_iso("2027-05-10") == "2027-05-10"
    assert iso_equal("2027-05-10T17:00", "2027-05-10T17:00:00")
    assert not iso_equal("2027-05-10", "2027-05-10T00:00:00")
    assert not iso_equal("2027-05-10T17:00:00", "2027-05-10T17:00:00Z")


def test_fractional_seconds_are_not_discarded_during_utc_normalization():
    assert not iso_equal(
        "2027-05-10T17:00:00.100+09:00",
        "2027-05-10T08:00:00.900Z",
    )
