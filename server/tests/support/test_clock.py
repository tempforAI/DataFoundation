"""时间桩自测(17 §5.5;P1-04 扩充的 SystemClock、OffsetClock、cron_due)。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.support.clock import DEFAULT_NOW, FrozenClock, OffsetClock, SystemClock, cron_due


def test_offset_clock_follows_base_with_adjustable_offset() -> None:
    base = FrozenClock()
    clock = OffsetClock(base, -90)
    assert clock.now() == DEFAULT_NOW - timedelta(seconds=90)
    base.advance(seconds=30)
    clock.offset_seconds = 45
    assert clock.now() == DEFAULT_NOW + timedelta(seconds=75)


def test_system_clock_is_utc_aware() -> None:
    now = SystemClock().now()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    ("expr", "moment", "due"),
    [
        ("* * * * *", datetime(2026, 12, 16, 3, 7, tzinfo=UTC), True),
        ("0 2 * * *", datetime(2026, 12, 16, 2, 0, tzinfo=UTC), True),
        ("0 2 * * *", datetime(2026, 12, 16, 2, 1, tzinfo=UTC), False),
        ("*/15 * * * *", datetime(2026, 12, 16, 9, 45, tzinfo=UTC), True),
        ("*/15 * * * *", datetime(2026, 12, 16, 9, 50, tzinfo=UTC), False),
        ("0 8-18/2 * * *", datetime(2026, 12, 16, 12, 0, tzinfo=UTC), True),
        ("0 8-18/2 * * *", datetime(2026, 12, 16, 13, 0, tzinfo=UTC), False),
        ("30 6 1,15 * *", datetime(2026, 12, 15, 6, 30, tzinfo=UTC), True),
        # 2026-12-20 是周日(0);日与周都受限时取「或」
        ("0 0 1 * 0", datetime(2026, 12, 20, 0, 0, tzinfo=UTC), True),
        ("0 0 1 * 0", datetime(2026, 12, 21, 0, 0, tzinfo=UTC), False),
        ("0 0 * * 1-5", datetime(2026, 12, 19, 0, 0, tzinfo=UTC), False),  # 周六
        ("0 0 * 2 *", datetime(2026, 12, 1, 0, 0, tzinfo=UTC), False),
    ],
)
def test_cron_due(expr: str, moment: datetime, due: bool) -> None:
    assert cron_due(expr, moment) is due


@pytest.mark.parametrize("expr", ["* * * *", "61 * * * *", "*/0 * * * *", "5-1 * * * *"])
def test_cron_rejects_bad_expressions(expr: str) -> None:
    with pytest.raises(ValueError):
        cron_due(expr, DEFAULT_NOW)
