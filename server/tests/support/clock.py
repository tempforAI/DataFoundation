"""测试用的注入时钟(17 §2.2「时间一律经注入的时钟」、§5.5 时间桩)。

业务代码不直接读系统时钟(00 §5.1「时间」),而是接收一个带 `now()` 的时钟对象;测试里传入
`FrozenClock`,时间只在测试显式 `advance()` 时前进,保证生效期边界(07:D-11)、缓存过期(07:D-21)、
cron(08:S-30)这类用例可重复。缺省「今天」与评测数据的固定「今天」一致(17 §9 B12:种子 20261216)。

P1-04 在此基础上扩充时间桩;接口(`now()` 返回带时区的 UTC 时间)保持不变。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

DEFAULT_NOW = datetime(2026, 12, 16, 0, 0, 0, tzinfo=UTC)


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
