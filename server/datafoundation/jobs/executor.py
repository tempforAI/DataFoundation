"""执行器:认领、心跳续租、执行、写回、退避重试、停机收尾(08 §8.6–§8.8)。

`df-worker` 主循环与档 1 `df-server` 内嵌执行器是同一个类,只差三处(08 §2.7):
- 认领种类:worker 认领全部登记过的种类;内嵌执行器只认领 08 §2.7「认领任务」
  一行(`kinds.EMBEDDED_KINDS`);
- 并发:worker `DF_WORKER_CONCURRENCY`(缺省 2);内嵌执行器固定 1;
- 心跳行 `df_worker_heartbeats.role`:`worker` / `embedded`(由 `jobs.runtime` 写)。

节拍(08 §8.6):每 2 秒一轮,逐条认领直到没有空位或没有到期任务;每 30 秒续租一次,续租更新到 0 行
= 租约已丢(他人在租约过期后重领,或任务被取消)→ 立即中止处理函数,**不写任何结果**。
写回条件带 `locked_by` 与认领时的 `attempts`,迟到的一方覆盖不了结果(主程序契约§15.3.1)。

结论与重试(08 §8.7):成功 `done`;`JobFailed` → `failed`;`JobNotNeeded` → `canceled`;
`JobRetry`、超时与其他异常 → 第 1、2、3 次失败后分别隔 1、5、30 分钟回 `pending`,用尽 `failed`。
认领时 `attempts` 已超过上限(反复崩溃)→ 直接 `failed`(08 §8.6 末条)。单个任务的异常被兜住,
不拖垮进程(08 §8.8)。

停机(08 §8.8):停止认领;在途任务最多等 30 秒;仍未结束的取消(处理函数收到 CancelledError,
已提交的分块保留),**不写回**——锁留给租约过期后由他人重领。启动时 `recover()` 把本机遗留的
`running` 任务放回(`df.release_host_jobs`,attempts 不回退)。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from datafoundation.clock import Clock
from datafoundation.jobs import queue
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, JobRetry, LeaseLost
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import Entry, JobContext, Registry
from datafoundation.logs import bind_context
from datafoundation.store import Database, StoreError

log = logging.getLogger(__name__)

BACKOFF = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30))  # 08 §8.7
CLAIM_INTERVAL = 2.0  # 08 §8.6 认领节拍
HEARTBEAT_INTERVAL = 30.0  # 08 §8.6 心跳
SHUTDOWN_GRACE = 30.0  # 08 §8.8 停机等在途任务
LEASE_SECONDS = queue.LEASE.total_seconds()


def backoff(attempts: int) -> timedelta:
    """第 n 次失败后的等待(n 从 1 起);超出表长按最后一档。"""
    return BACKOFF[min(max(attempts, 1), len(BACKOFF)) - 1]


@dataclass(frozen=True)
class Outcome:
    status: str  # done / failed / canceled / retry
    result: Mapping[str, Any] | None = None
    error: str = ""


class Executor:
    """一个进程里的任务执行器。`role` 为 `worker` 或 `embedded`。"""

    def __init__(
        self,
        db: Database,
        registry: Registry,
        clock: Clock,
        *,
        worker_id: str,
        role: str,
        concurrency: int,
        tenant_limit: int,
        claim_interval: float = CLAIM_INTERVAL,
        heartbeat_interval: float = HEARTBEAT_INTERVAL,
        shutdown_grace: float = SHUTDOWN_GRACE,
    ) -> None:
        if role not in ("worker", "embedded"):
            raise ValueError(f"未知执行器角色:{role}")
        self.db = db
        self.registry = registry
        self.clock = clock
        self.worker_id = worker_id
        self.role = role
        # 08 §2.7:内嵌执行器并发 1。
        self.concurrency = 1 if role == "embedded" else concurrency
        self.tenant_limit = tenant_limit
        self.kinds = registry.claimable(embedded=role == "embedded")
        self.claim_interval = claim_interval
        self.heartbeat_interval = heartbeat_interval
        self.shutdown_grace = shutdown_grace
        self._inflight: set[asyncio.Task[None]] = set()
        self._wake = asyncio.Event()
        self._stopping = False

    @property
    def running_jobs(self) -> int:
        return len(self._inflight)

    @property
    def host(self) -> str:
        return self.worker_id.split(":", 1)[0]

    async def recover(self) -> int:
        """启动时放回本机遗留的 `running` 任务(08 §8.8)。"""
        released = await queue.release_host(self.db, self.host)
        if released:
            log.info("jobs.recovered", extra={"released": released, "host_jobs": released})
        return released

    # ------------------------------------------------------------ 主循环

    async def run(self, stop: asyncio.Event) -> None:
        """认领循环,直到 `stop` 置位;退出前按 08 §8.8 收尾。"""
        try:
            while not stop.is_set():
                self._wake.clear()
                await self.fill(stop)
                waiters = [
                    asyncio.ensure_future(stop.wait()),
                    asyncio.ensure_future(self._wake.wait()),
                ]
                try:
                    await asyncio.wait(
                        waiters, timeout=self.claim_interval, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    for w in waiters:
                        w.cancel()
        finally:
            await self.drain()

    async def fill(self, stop: asyncio.Event | None = None) -> int:
        """认领直到没有空位、没有到期任务或收到停机信号;返回本轮认领条数。"""
        started = 0
        while (
            not self._stopping
            and (stop is None or not stop.is_set())
            and len(self._inflight) < self.concurrency
            and self.kinds
        ):
            try:
                job = await queue.claim(self.db, self.kinds, self.tenant_limit, self.worker_id)
            except StoreError:
                log.warning("jobs.claim_failed")
                break
            if job is None:
                break
            task = asyncio.create_task(self._execute(job), name=f"job:{job.id}")
            self._inflight.add(task)
            task.add_done_callback(self._done)
            started += 1
        return started

    def _done(self, task: asyncio.Task[None]) -> None:
        self._inflight.discard(task)
        self._wake.set()  # 空出位子,立刻再认领,不等下一拍

    async def run_until_idle(self) -> None:
        """认领并执行到没有到期任务为止(测试与一次性运维命令用)。"""
        while True:
            await self.fill()
            if not self._inflight:
                return
            await asyncio.wait(set(self._inflight), return_when=asyncio.FIRST_COMPLETED)

    async def drain(self) -> None:
        """停止认领;在途任务最多等 `shutdown_grace` 秒,仍未结束的取消且不写回(08 §8.8)。"""
        self._stopping = True
        if not self._inflight:
            return
        _, pending = await asyncio.wait(set(self._inflight), timeout=self.shutdown_grace)
        for task in pending:
            task.cancel()
        if pending:
            log.warning("jobs.shutdown_abandoned", extra={"abandoned": len(pending)})
            await asyncio.gather(*pending, return_exceptions=True)

    # ------------------------------------------------------------ 单个任务

    async def _execute(self, job: Job) -> None:
        with bind_context(job_id=str(job.id), job_kind=job.kind, tenant_id=str(job.tenant_id)):
            entry = self.registry.get(job.kind)
            ctx = JobContext(self.db, job, self.clock)
            if entry is None or job.exhausted:
                # 反复崩溃超过上限,或本进程没有该种类的处理函数(认领范围按登记表算,正常不会发生)。
                reason = queue.EXHAUSTED_MESSAGE if entry is not None else "没有该种类的处理函数"
                await self._write(ctx, entry, Outcome("failed", error=reason))
                return
            outcome = await self._run_handler(ctx, entry)
            if outcome is None or ctx.lease_lost.is_set():
                log.warning("jobs.lease_lost")
                return
            await self._write(ctx, entry, outcome)

    async def _run_handler(self, ctx: JobContext, entry: Entry) -> Outcome | None:
        """执行处理函数并守着租约;租约已丢返回 None。本协程被取消(停机)时向上抛。"""
        work = asyncio.create_task(self._call(ctx, entry))
        beat = asyncio.create_task(self._keep_lease(ctx, work))
        try:
            result = await work
            return Outcome("done", result=result)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                work.cancel()
                raise  # 停机:不写回,锁留给租约过期(08 §8.8)
            return None  # 心跳发现租约已丢,处理函数被我们取消
        except LeaseLost:
            return None
        except JobFailed as exc:
            return Outcome("failed", error=str(exc))
        except JobNotNeeded as exc:
            return Outcome("canceled", error=str(exc))
        except TimeoutError:
            return Outcome("retry", error=f"执行超过 {int(entry.timeout.total_seconds())} 秒")
        except JobRetry as exc:
            return Outcome("retry", error=str(exc))
        except Exception as exc:  # 单个任务的异常被兜住(08 §8.8)
            log.exception("jobs.handler_error")
            return Outcome("retry", error=f"{type(exc).__name__}: {exc}")
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat

    @staticmethod
    async def _call(ctx: JobContext, entry: Entry) -> Mapping[str, Any] | None:
        async with asyncio.timeout(entry.timeout.total_seconds()):
            return await entry.handler(ctx)

    async def _keep_lease(self, ctx: JobContext, work: asyncio.Task[Any]) -> None:
        """每 `heartbeat_interval` 秒续租;0 行 = 租约已丢,中止处理函数(08 §8.6)。

        元数据库暂时不可用时继续尝试;距上次成功续租已满一个租约(2 分钟)仍未成功,也按租约已丢处理:
        此时别的进程可能已经重领。单调时钟只用来量间隔(架构守卫 system-clock 允许)。
        """
        last_ok = time.monotonic()
        while True:
            await asyncio.sleep(self.heartbeat_interval)
            try:
                alive = await queue.heartbeat(self.db, ctx.job)
                if alive:
                    last_ok = time.monotonic()
            except StoreError:
                alive = time.monotonic() - last_ok < LEASE_SECONDS
                log.warning("jobs.heartbeat_failed")
            if not alive:
                ctx.lease_lost.set()
                work.cancel()
                return

    async def _write(self, ctx: JobContext, entry: Entry | None, outcome: Outcome) -> None:
        """写回结论;`followup` 与终态在同一个租户事务里(08 §8.2、§8.4)。"""
        job = ctx.job
        status = outcome.status
        if status == "retry" and job.attempts >= job.max_attempts:
            status = "failed"  # 08 §8.7 用尽
        try:
            async with self.db.in_tenant(job.tenant_id) as tx:
                if status == "retry":
                    written = await queue.retry_later(tx, job, backoff(job.attempts), outcome.error)
                else:
                    written = await queue.finish(
                        tx, job, status, result=outcome.result, error=outcome.error
                    )
                    if written and entry is not None and entry.followup is not None:
                        if status in ("done", "failed"):
                            await entry.followup(tx, ctx, status)
        except StoreError:
            # 写不回:租约到期后由他人重领(attempts 已计),不在这里重试。
            log.exception("jobs.writeback_failed")
            return
        if not written:
            log.warning("jobs.lease_lost")
            return
        log.info("jobs.finished", extra={"status": status, "attempts": job.attempts})
