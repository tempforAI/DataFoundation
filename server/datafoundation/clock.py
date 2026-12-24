"""产品代码的唯一系统时钟入口(00 §5.1「时间」、17 §2.2)。

架构守卫 `system-clock` 只放行名为 clock.py 的模块。

业务代码接收一个带 `now()` 的时钟对象,不直接读系统时间;测试里换成 `tests.support.clock.FrozenClock`
(接口一致:`now()` 返回带 UTC 时区的时间,02 §12「存储一律 UTC」)。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    """读操作系统时钟;只返回 UTC。"""

    def now(self) -> datetime:
        return datetime.now(UTC)


SYSTEM_CLOCK = SystemClock()
