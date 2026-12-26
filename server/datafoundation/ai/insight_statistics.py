"""Reserved deterministic anomaly detection over authorized aggregate buckets.

No metric query, raw rows, model, narration, storage, or authorization issuer.
A future trusted caller must provide the current viewer's chronological,
complete metric buckets (including explicit None gaps) from the real gateway.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Literal

Grain = Literal["day", "week", "month", "quarter", "year"]
Direction = Literal["higher_is_better", "lower_is_better", "neutral"]
Judgement = Literal["better", "worse", "neutral"]
Method = Literal["change", "3sigma", "seasonal"]
_WINDOW: dict[Grain, int] = {"day": 28, "week": 8, "month": 12, "quarter": 8, "year": 0}


class StatisticsInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("insight_statistics_invalid")


@dataclass(frozen=True)
class AggregateSeries:
    # Oldest to newest, preceding the current bucket. Never raw data.
    current: Decimal | None
    comparison: Decimal | None
    grain: Grain | None
    history: tuple[Decimal | None, ...]
    display_precision: Decimal
    desired_direction: Direction = "neutral"


@dataclass(frozen=True)
class Anomaly:
    method: Method
    delta: Fraction
    judgement: Judgement
    comparison: Fraction
    # Exact fraction internally, no rounded number is used for decisions.
    relative: Fraction | None = None
    z_squared: Fraction | None = None


def _fraction(value: Decimal | None) -> Fraction | None:
    if value is None:
        return None
    if type(value) is not Decimal or not value.is_finite():
        raise StatisticsInvalid()
    # Bound the input representation before constructing integer fractions.
    if len(value.as_tuple().digits) > 28:
        raise StatisticsInvalid()
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or not -12 <= exponent <= 12:
        raise StatisticsInvalid()
    return Fraction(value)


def _judgement(delta: Fraction, direction: Direction) -> Judgement:
    if not delta or direction == "neutral":
        return "neutral"
    improving = (delta > 0) == (direction == "higher_is_better")
    return "better" if improving else "worse"


def _relative(
    value: Fraction,
    comparison: Fraction,
    direction: Direction,
    method: Method,
    threshold: Fraction,
    minimum: Fraction = Fraction(0),
) -> Anomaly | None:
    if comparison == 0:
        return None
    change = value - comparison
    ratio = change / abs(comparison)
    if abs(ratio) < threshold or abs(change) < minimum:
        return None
    return Anomaly(method, change, _judgement(change, direction), comparison, ratio)


def detect_anomalies(series: AggregateSeries) -> tuple[Anomaly, ...]:
    """Fixed original default thresholds; missing data never implies zero."""
    if (
        type(series) is not AggregateSeries
        or series.grain not in {None, "day", "week", "month", "quarter", "year"}
        or series.desired_direction not in {"higher_is_better", "lower_is_better", "neutral"}
        or type(series.history) is not tuple
        or len(series.history) > 28
        or (series.grain is None and series.history)
    ):
        raise StatisticsInvalid()
    current = _fraction(series.current)
    comparison = _fraction(series.comparison)
    precision = _fraction(series.display_precision)
    history = tuple(_fraction(x) for x in series.history)
    if precision is None or precision <= 0:
        raise StatisticsInvalid()
    if current is None:
        return ()
    result: list[Anomaly] = []
    if comparison is not None:
        change = _relative(
            current,
            comparison,
            series.desired_direction,
            "change",
            Fraction(1, 5),
            max(abs(comparison) / 20, precision),
        )
        if change is not None:
            result.append(change)
    if series.grain is None:
        return tuple(result)

    # Sample variance with exact rational comparisons. Use only contiguous
    # nonmissing history, at least eight and at most the spec's window.
    window = _WINDOW[series.grain]
    recent = history[-window:] if window else ()
    if len(recent) >= 8 and all(x is not None for x in recent):
        actual = tuple(x for x in recent if x is not None)
        mean = sum(actual, Fraction(0)) / len(actual)
        variance = sum(((x - mean) ** 2 for x in actual), Fraction(0)) / (len(actual) - 1)
        delta = current - mean
        if variance > 0 and delta * delta >= 9 * variance:
            result.append(
                Anomaly(
                    "3sigma",
                    delta,
                    _judgement(delta, series.desired_direction),
                    mean,
                    z_squared=delta * delta / variance,
                )
            )

    seasonal: Fraction | None = None
    if series.grain == "day" and len(history) >= 28:
        # Same weekday in the preceding four weeks: each must exist.
        weekday = (history[-7], history[-14], history[-21], history[-28])
        if all(x is not None for x in weekday):
            sorted_values = sorted(x for x in weekday if x is not None)
            seasonal = (sorted_values[1] + sorted_values[2]) / 2
    elif series.grain == "month" and len(history) >= 13:
        seasonal = history[-12]
    if seasonal is not None:
        anomaly = _relative(
            current,
            seasonal,
            series.desired_direction,
            "seasonal",
            Fraction(1, 4),
        )
        if anomaly is not None:
            result.append(anomaly)
    return tuple(result)
