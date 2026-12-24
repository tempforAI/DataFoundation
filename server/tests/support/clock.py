"""测试用的注入时钟(17 §2.2「时间一律经注入的时钟」、§5.5 时间桩)。

业务代码不直接读系统时钟(00 §5.1「时间」),而是接收一个带 `now()` 的时钟对象;测试里传入
`FrozenClock`,时间只在测试显式 `advance()` 时前进,保证生效期边界(07:D-11)、缓存过期(07:D-21)、
cron(08:S-30)这类用例可重复。缺省「今天」与评测数据的固定「今天」一致(17 §9 B12:种子 20261216)。

P1-04 在此基础上扩充时间桩(接口 `now()` 返回带时区的 UTC 时间保持不变):

- `FrozenClock`:只在显式推进时变化(单元测试缺省)。
- `SystemClock`:真实时钟,给独立运行的桩与夹具服务用
  (本文件名为 clock.py,架构守卫 system-clock 允许它读系统时间)。
- `OffsetClock`:在另一个时钟上加固定偏移,供样例主程序桩的「时钟偏移」(17 §5.1)与令牌时钟容差用例。
- `Clock`:以上三者共同的协议;桩、夹具服务只依赖它。
- `cron_due`:判断五段式 cron 在某一分钟是否触发,给调度类用例(08:S-30)对拍用。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Protocol

DEFAULT_NOW = datetime(2026, 12, 16, 0, 0, 0, tzinfo=UTC)


class Clock(Protocol):
    def now(self) -> datetime: ...


class FrozenClock:
    """只在显式推进时变化的时钟;`now()` 永远返回带 UTC 时区的时间(02 §12:存储一律 UTC)。"""

    def __init__(self, start: datetime = DEFAULT_NOW) -> None:
        if start.tzinfo is None or start.utcoffset() != timedelta(0):
            # 不接受本地时间或非 UTC 偏移:业务按天、按月的切分用主程序业务时区另算(02 §12),
            # 时钟本身只给 UTC,避免测试悄悄依赖运行机器的时区。
            raise ValueError("FrozenClock 需要 UTC 时间")
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float = 0.0, **kwargs: float) -> datetime:
        """向前推进;不允许倒退(倒退的时钟会让「只增不改」类断言失去意义)。"""
        delta = timedelta(seconds=seconds, **kwargs)
        if delta < timedelta(0):
            raise ValueError("时钟不能倒退")
        self._now = self._now + delta
        return self._now

    def set(self, moment: datetime) -> None:
        if moment.tzinfo is None or moment.utcoffset() != timedelta(0):
            raise ValueError("FrozenClock 需要 UTC 时间")
        if moment < self._now:
            raise ValueError("时钟不能倒退")
        self._now = moment


class SystemClock:
    """真实时钟(UTC)。只给独立运行的测试服务(桩、夹具)用;单元测试一律用 FrozenClock。"""

    def now(self) -> datetime:
        return datetime.fromtimestamp(time.time(), tz=UTC)


class OffsetClock:
    """在底层时钟上加一个可调的偏移(秒,可为负):模拟对方机器的时钟比我们快或慢。"""

    def __init__(self, base: Clock, offset_seconds: float = 0.0) -> None:
        self._base = base
        self.offset_seconds = offset_seconds

    def now(self) -> datetime:
        return self._base.now() + timedelta(seconds=self.offset_seconds)


# ---------------------------------------------------------------- cron(五段式,分 时 日 月 周)

_CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))


def _cron_field(spec: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            step = int(step_text)
            if step <= 0:
                raise ValueError(f"cron 步长必须为正:{spec!r}")
        if part == "*":
            start, end = low, high
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = end = int(part)
        if start < low or end > high or start > end:
            raise ValueError(f"cron 字段越界:{spec!r}(允许 {low}-{high})")
        values.update(range(start, end + 1, step))
    return values


def cron_due(expr: str, moment: datetime) -> bool:
    """`moment` 所在的这一分钟是否命中 cron 表达式(周日 = 0;日与周都受限时按 cron 惯例取「或」)。

    只覆盖调度用例要对拍的五段式子集(`*`、数字、区间、列表、步长),不支持别名与秒级字段;
    时区由调用方先换算好(08 §9 调度按主程序业务时区解释 cron,02 §12)。
    """
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError(f"cron 需要五段:{expr!r}")
    sets = [_cron_field(f, lo, hi) for f, (lo, hi) in zip(fields, _CRON_RANGES, strict=True)]
    minute, hour, dom, month, dow = sets
    weekday = (moment.weekday() + 1) % 7
    if moment.minute not in minute or moment.hour not in hour or moment.month not in month:
        return False
    dom_any, dow_any = fields[2] == "*", fields[4] == "*"
    if dom_any or dow_any:
        return moment.day in dom and weekday in dow
    return moment.day in dom or weekday in dow
