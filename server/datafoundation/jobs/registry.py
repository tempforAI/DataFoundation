"""任务处理函数的登记表(08 §8.9「在哪执行」;02 §5.1 `jobs` 只管排程与执行,业务在各自模块)。

各业务模块把自己种类的处理函数登记到一个 `Registry`,由装配处(`jobs.runtime`)传给执行器:

```python
registry.register("source_health", check_source_health, timeout=timedelta(minutes=5))
```

- 处理函数签名 `async def handler(ctx: JobContext) -> Mapping | None`:返回值写进 `df_jobs.result`
  (摘要:计数、快照号;详细记录在各自运行表,08 §8.5);结论用 `jobs.errors` 的异常表达(08 §8.7)。
- 处理函数自己开租户事务(`ctx.tenant()`);**不要**在处理函数里改 `df_jobs` 本行。
- `followup(tx, ctx, status)`:任务写终态(`done` 或最终 `failed`)的**同一个租户事务**里调用,
  用来排下一次计划、触发下游(08 §8.2「每次执行时在同一事务里排下一次」、§8.4、§8.7 末条
  「最终失败照常排下一次计划」)。租约已丢时不调用。
- `timeout`:单次执行的上限,超时按可重试失败处理(00 §5.1「外部交互都设超时」)。
- 登记表不是全局单例:测试与两种进程各自装配,避免导入顺序决定可执行种类。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from datafoundation.clock import Clock
from datafoundation.jobs.errors import LeaseLost
from datafoundation.jobs.kinds import ALL_KINDS, EMBEDDED_KINDS
from datafoundation.jobs.queue import Job
from datafoundation.store import Database, Tx

DEFAULT_TIMEOUT = timedelta(minutes=30)  # 【假设】未单独规定的种类,单次执行上限 30 分钟


@dataclass
class JobContext:
    """交给处理函数的执行上下文。`lease_lost` 在心跳发现租约已丢时置位。"""

    db: Database
    job: Job
    clock: Clock
    lease_lost: asyncio.Event = field(default_factory=asyncio.Event)

    def tenant(self) -> AbstractAsyncContextManager[Tx]:
        """该任务租户的租户事务(05 §1.4;认领之后的读写一律进租户上下文,08 §8.6)。"""
        return self.db.in_tenant(self.job.tenant_id)

    def ensure_lease(self) -> None:
        """长任务在分块之间调用:租约已丢就立即停下(协作中止,08 §8.6)。"""
        if self.lease_lost.is_set():
            raise LeaseLost(str(self.job.id))


Handler = Callable[[JobContext], Awaitable[Mapping[str, Any] | None]]
Followup = Callable[[Tx, JobContext, str], Awaitable[None]]


@dataclass(frozen=True)
class Entry:
    kind: str
    handler: Handler
    timeout: timedelta
    followup: Followup | None


class Registry:
    """种类 → 处理函数。"""

    def __init__(self) -> None:
        self._entries: dict[str, Entry] = {}

    def register(
        self,
        kind: str,
        handler: Handler,
        *,
        timeout: timedelta = DEFAULT_TIMEOUT,
        followup: Followup | None = None,
    ) -> None:
        if kind not in ALL_KINDS:
            raise ValueError(f"未知任务种类:{kind}")
        if kind in self._entries:
            raise ValueError(f"任务种类重复登记:{kind}")
        if timeout <= timedelta(0):
            raise ValueError("timeout 必须为正")
        self._entries[kind] = Entry(kind, handler, timeout, followup)

    def get(self, kind: str) -> Entry | None:
        return self._entries.get(kind)

    def kinds(self) -> list[str]:
        return sorted(self._entries)

    def claimable(self, *, embedded: bool) -> list[str]:
        """本进程认领哪些种类:登记过处理函数的;内嵌执行器再与 08 §2.7 那一行求交(08:S-10)。"""
        kinds = self.kinds()
        if embedded:
            kinds = [k for k in kinds if k in EMBEDDED_KINDS]
        return kinds
