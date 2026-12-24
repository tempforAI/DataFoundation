"""cron 调度的计算(08 §8.1–§8.2)。只做时间推算,不碰数据库。

对外:
- `validate_cron(expr, min_interval_seconds, tz)`:保存调度前校验;不合法抛 `ScheduleError`,
  `code` 为 12 §5 的 `schedule_cron_invalid` / `schedule_interval_too_short`(422)。
- `next_fire(expr, tz, after)`:严格晚于 `after` 的下一次触发时刻(UTC)。
- `upcoming(expr, tz, after, n)`:未来 n 次(页面预览给 5 次,08 §8.1「日与周」)。
- `business_zone(name)`:IANA 时区名 → `ZoneInfo`;空或不认识的按 UTC【假设,见 P1-05 日志】。

写法(08 §8.1):标准 5 段;`@hourly`、`@daily`、`@weekly`、`@monthly`;croniter 支持的 `L`、`#`、`W`;
不允许 6 段(秒)——croniter 自己接受 6 段,所以段数由这里先判。

夏令时(08 §8.1:「不存在的本地时刻跳过、重复的本地时刻只触发一次」)。实测 croniter 8.0.0 在带时区的
基准时间上:春季不存在的 02:30 会顺延到 03:00 触发,秋季重复的 01:30 会触发两次——都与规定不符。
所以这里**按本地墙上时间(不带时区)推算**,每个墙上时刻天然只出现一次;再换回带时区时间:
换不回原墙上时刻的(落在拨快的空档里)= 不存在,跳过;重复时刻取第一次(fold=0)。
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, croniter

MACROS = frozenset({"@hourly", "@daily", "@weekly", "@monthly"})
PREVIEW_COUNT = 5  # 08 §8.1 页面预览未来 5 次
INTERVAL_SAMPLES = 10  # 08 §8.1 最小间隔:取未来 10 次触发时刻
_FIELD = re.compile(r"^\S+$")


class ScheduleError(ValueError):
    """调度不合法;`code` 是 12 §5 的错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def business_zone(name: str | None) -> ZoneInfo:
    if not name:
        return ZoneInfo("UTC")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _check_syntax(expr: str) -> str:
    text = " ".join(expr.split())
    if text.startswith("@"):
        if text not in MACROS:
            raise ScheduleError(
                "schedule_cron_invalid", "只允许 @hourly、@daily、@weekly、@monthly"
            )
        return text
    fields = text.split(" ")
    if len(fields) != 5 or not all(_FIELD.match(f) for f in fields):
        raise ScheduleError("schedule_cron_invalid", "cron 必须是 5 段(分 时 日 月 周)")
    if not croniter.is_valid(text):
        raise ScheduleError("schedule_cron_invalid", "cron 写法不合法")
    return text


def _wall_times(expr: str, start: datetime) -> Iterator[datetime]:
    """从不带时区的本地墙上时间 `start` 起,逐个给出触发的墙上时刻(不带时区)。"""
    it = croniter(expr, start)
    while True:
        try:
            wall = it.get_next(datetime)
        except CroniterBadDateError as exc:
            # 例如 2 月 31 日:字段语法合法,但找不到任何可执行日期。
            # 校验、预览与调度统一使用约定的业务错误码,不暴露库异常。
            raise ScheduleError("schedule_cron_invalid", "cron 找不到可执行日期") from exc
        yield wall


def _exists(wall: datetime, zone: ZoneInfo) -> bool:
    aware = wall.replace(tzinfo=zone, fold=0)
    return aware.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == wall


def _fires(expr: str, zone: ZoneInfo, after: datetime) -> Iterator[datetime]:
    if after.tzinfo is None:
        raise ValueError("after 必须带时区")
    text = _check_syntax(expr)
    # 从本地墙上时间往回退一小时起算:秋季回拨时 `after` 可能处在重复的那一小时(fold=1),
    # 它对应的墙上时刻里有比 after 更早的;下面按 UTC 严格大于 after 过滤。
    start = after.astimezone(zone).replace(tzinfo=None) - timedelta(hours=1)
    for wall in _wall_times(text, start):
        if not _exists(wall, zone):
            continue  # 拨快的空档里不存在的本地时刻:跳过
        moment = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if moment > after:
            yield moment


def next_fire(expr: str, zone: ZoneInfo, after: datetime) -> datetime:
    """严格晚于 `after` 的下一次触发(UTC)。停机错过多次时调用方以「现在」为 after:只补跑一次(08
    §8.2)。"""
    return next(_fires(expr, zone, after))


def upcoming(expr: str, zone: ZoneInfo, after: datetime, n: int = PREVIEW_COUNT) -> list[datetime]:
    fires = _fires(expr, zone, after)
    return [next(fires) for _ in range(n)]


def validate_cron(expr: str, *, min_interval_seconds: int, zone: ZoneInfo, now: datetime) -> str:
    """校验并返回规整后的写法(多余空白合并)。

    最小间隔(08 §8.1):取未来 10 次触发,相邻间隔的最小值须 ≥ `DF_SCHEDULE_MIN_INTERVAL_SECONDS`。
    """
    text = _check_syntax(expr)
    fires = upcoming(text, zone, now, INTERVAL_SAMPLES)
    gaps = [(b - a).total_seconds() for a, b in zip(fires, fires[1:], strict=False)]
    if gaps and min(gaps) < min_interval_seconds:
        raise ScheduleError(
            "schedule_interval_too_short", f"相邻两次触发至少间隔 {min_interval_seconds} 秒"
        )
    return text
