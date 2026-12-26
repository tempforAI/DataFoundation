from dataclasses import replace
from decimal import Decimal
from fractions import Fraction

import pytest

from datafoundation.ai.insight_statistics import (
    AggregateSeries,
    StatisticsInvalid,
    detect_anomalies,
)

D = Decimal


def test_change_exact_threshold_and_negative_comparison() -> None:
    series = AggregateSeries(D("120"), D("100"), None, (), D("0.01"), "lower_is_better")
    (mark,) = detect_anomalies(series)
    assert (mark.method, mark.relative, mark.delta, mark.judgement) == (
        "change",
        Fraction(1, 5),
        Fraction(20),
        "worse",
    )
    assert not detect_anomalies(replace(series, current=D("119.999")))
    (negative,) = detect_anomalies(replace(series, current=D("-120"), comparison=D("-100")))
    assert negative.relative == Fraction(-1, 5) and negative.judgement == "better"


def test_display_precision_and_zero_or_missing_comparison() -> None:
    series = AggregateSeries(D("0.012"), D("0.01"), None, (), D("0.01"))
    assert not detect_anomalies(series)
    assert not detect_anomalies(replace(series, comparison=D("0")))
    assert not detect_anomalies(replace(series, comparison=None))
    assert not detect_anomalies(replace(series, current=None))


def test_sample_variance_and_gap_not_invented() -> None:
    h = (D("9"), D("11")) * 4
    series = AggregateSeries(D("15"), None, "week", h, D("1"), "higher_is_better")
    (mark,) = detect_anomalies(series)
    assert mark.method == "3sigma" and mark.comparison == 10 and mark.z_squared == Fraction(175, 8)
    assert mark.judgement == "better"
    assert not detect_anomalies(replace(series, current=D("11")))
    assert not detect_anomalies(replace(series, history=(None, *h[1:])))
    assert not detect_anomalies(replace(series, history=h[:7]))
    assert not detect_anomalies(replace(series, history=(D("10"),) * 8))
    assert not detect_anomalies(replace(series, grain="year"))


def test_daily_same_weekday_median_and_monthly_alignment() -> None:
    values: list[Decimal | None] = [None] * 28
    for i, value in zip((7, 14, 21, 28), ("4", "8", "12", "16"), strict=True):
        values[-i] = D(value)
    daily = AggregateSeries(D("12.5"), None, "day", tuple(values), D("0.01"))
    (mark,) = detect_anomalies(daily)
    assert mark.method == "seasonal" and mark.comparison == 10 and mark.relative == Fraction(1, 4)
    values[-21] = None
    assert not detect_anomalies(replace(daily, history=tuple(values)))
    monthly = AggregateSeries(D("80"), None, "month", (None, D("100"), *([None] * 11)), D("1"))
    assert not detect_anomalies(monthly)
    (mark,) = detect_anomalies(replace(monthly, current=D("75")))
    assert mark.method == "seasonal" and mark.relative == Fraction(-1, 4)
    assert not detect_anomalies(replace(monthly, current=D("75"), history=monthly.history[1:]))


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "1e1000000", "1e-1000000"])
def test_bounded_decimal_inputs(bad: str) -> None:
    series = AggregateSeries(D(bad), D("10"), None, (), D("1"))
    with pytest.raises(StatisticsInvalid):
        detect_anomalies(series)


def test_no_grain_history_and_impossible_precision() -> None:
    series = AggregateSeries(D("20"), D("10"), None, (), D("0"))
    with pytest.raises(StatisticsInvalid):
        detect_anomalies(series)
    with pytest.raises(StatisticsInvalid):
        detect_anomalies(replace(series, display_precision=D("1"), history=(D("10"),)))
