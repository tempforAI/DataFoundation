"""cron 校验与推算(08 §8.1–§8.2;08:S-30 的期一单元部分,正式验收在 P2-05)。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from datafoundation.jobs.schedule import (
    ScheduleError,
    business_zone,
    next_fire,
    upcoming,
    validate_cron,
)
from tests.support.clock import FrozenClock, cron_due

SHANGHAI = ZoneInfo("Asia/Shanghai")
NEW_YORK = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 16, 0, 0, tzinfo=UTC)


@pytest.mark.req("08:S-30")
@pytest.mark.parametrize(
    "expr",
    [
        "bad",
        "* * * *",  # 4 段
        "0 0 * * * *",  # 6 段(秒)不允许,croniter 自己会接受
        "61 * * * *",
        "@yearly",  # 只允许四个别名
        "@reboot",
        "0 25 * * *",
        "0 0 31 2 *",  # 语法合法,但不存在触发日期
        "0 0 30 2 *",
    ],
)
def test_invalid_cron_is_rejected_with_422_code(expr: str) -> None:
    with pytest.raises(ScheduleError) as err:
        validate_cron(expr, min_interval_seconds=60, zone=SHANGHAI, now=NOW)
    assert err.value.code == "schedule_cron_invalid"


@pytest.mark.req("08:S-30")
@pytest.mark.parametrize(
    "expr",
    ["*/5 * * * *", "@hourly", "@daily", "@weekly", "@monthly", "0 0 L * *", "0 9 * * 1#2"],
)
def test_allowed_forms(expr: str) -> None:
    assert validate_cron(f"  {expr} ", min_interval_seconds=300, zone=SHANGHAI, now=NOW) == expr


@pytest.mark.req("08:S-30")
def test_interval_shorter_than_minimum_is_rejected() -> None:
    with pytest.raises(ScheduleError) as err:
        validate_cron("* * * * *", min_interval_seconds=300, zone=SHANGHAI, now=NOW)
    assert err.value.code == "schedule_interval_too_short"
    # 「0,1 * * * *」平均一小时两次,但相邻最小间隔只有 1 分钟:按最小值判(08 §8.1)
    with pytest.raises(ScheduleError):
        validate_cron("0,1 * * * *", min_interval_seconds=60 * 5, zone=SHANGHAI, now=NOW)
    validate_cron("*/5 * * * *", min_interval_seconds=300, zone=SHANGHAI, now=NOW)


@pytest.mark.req("08:S-30")
def test_fires_follow_the_business_timezone() -> None:
    # 每天 04:45(业务时区上海)= UTC 前一天 20:45
    fire = next_fire("45 4 * * *", SHANGHAI, NOW)
    assert fire == datetime(2026, 12, 16, 20, 45, tzinfo=UTC)
    assert fire.astimezone(SHANGHAI).hour == 4
    # 与测试设施里独立实现的 cron 对拍一整天:每 7 分钟一次的式子
    expr = "*/7 9-17 * * 1-5"
    fires = upcoming(expr, SHANGHAI, NOW, 40)
    for a, b in zip(fires, fires[1:], strict=False):
        assert a < b
        local = a.astimezone(SHANGHAI)
        assert cron_due(expr, local)
        step = local + timedelta(minutes=1)
        while step < b.astimezone(SHANGHAI):
            assert not cron_due(expr, step)
            step += timedelta(minutes=1)


@pytest.mark.req("08:S-30")
def test_missed_runs_fire_only_once_then_continue_from_now() -> None:
    clock = FrozenClock(NOW)
    planned = next_fire("0 * * * *", SHANGHAI, clock.now())  # 下一个整点
    clock.advance(hours=3, minutes=30)  # 停机错过了 3 次
    # 取出的是已过期的那一条(只有一条排着);执行后的下一次从现在往后算,不补中间两次
    after = max(clock.now(), planned)
    following = next_fire("0 * * * *", SHANGHAI, after)
    assert following == datetime(2026, 12, 16, 4, 0, tzinfo=UTC)
    assert following > clock.now()


@pytest.mark.req("08:S-30")
def test_dst_gap_is_skipped_and_repeated_hour_fires_once() -> None:
    # 2026-03-08 纽约 02:00 拨到 03:00:不存在的 02:30 跳过(croniter 自己会顺延到 03:00)
    spring = upcoming("30 2 * * *", NEW_YORK, datetime(2026, 3, 7, 12, 0, tzinfo=UTC), 2)
    assert [f.astimezone(NEW_YORK).day for f in spring] == [9, 10]
    assert all(f.astimezone(NEW_YORK).hour == 2 for f in spring)
    # 2026-11-01 纽约 02:00 回拨到 01:00:重复的 01:30 只触发一次(croniter 自己会触发两次)
    fall = upcoming("30 1 * * *", NEW_YORK, datetime(2026, 10, 31, 12, 0, tzinfo=UTC), 2)
    assert [f.astimezone(NEW_YORK).day for f in fall] == [1, 2]
    # 起点正落在重复的那一小时里(第二遍的 01:40):不会再排一次当天的 01:30
    second_pass = datetime(2026, 11, 1, 6, 40, tzinfo=UTC)  # = 01:40 EST
    assert next_fire("30 1 * * *", NEW_YORK, second_pass).astimezone(NEW_YORK).day == 2


def test_business_zone_falls_back_to_utc() -> None:
    assert business_zone(None) == ZoneInfo("UTC")
    assert business_zone("") == ZoneInfo("UTC")
    assert business_zone("Not/AZone") == ZoneInfo("UTC")
    assert business_zone("Asia/Shanghai") == SHANGHAI


def test_after_must_be_aware() -> None:
    with pytest.raises(ValueError):
        next_fire("@daily", SHANGHAI, datetime(2026, 1, 1))  # noqa: DTZ001


@pytest.mark.req("08:S-30")
def test_unsatisfiable_cron_preview_and_next_fire_report_the_domain_error() -> None:
    expr = "0 0 31 2 *"
    with pytest.raises(ScheduleError) as next_error:
        next_fire(expr, SHANGHAI, NOW)
    with pytest.raises(ScheduleError) as preview_error:
        upcoming(expr, SHANGHAI, NOW)
    assert next_error.value.code == preview_error.value.code == "schedule_cron_invalid"
    # 闰日合法,不能因为日期稀疏而拒绝。
    assert next_fire("0 0 29 2 *", SHANGHAI, NOW).astimezone(SHANGHAI).day == 29
