"""执行器的结论、重试、租约、停机行为(08 §8.6–§8.8;08:S-31–S-33 的单元部分)。

元数据库换成内存里的假队列(`FakeQueue`),只验执行器自己的判断;真库上的同一组行为在
`tests/live/jobs/` 里再验一遍。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from datafoundation.jobs import executor as executor_mod
from datafoundation.jobs import queue as real_queue
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, JobRetry
from datafoundation.jobs.executor import Executor, backoff
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database, DatabaseUnavailable, Tx
from tests.support.clock import FrozenClock

TENANT = uuid.uuid4()


@dataclass
class FakeQueue:
    pending: list[Job] = field(default_factory=list)
    writes: list[tuple[str, uuid.UUID, Any]] = field(default_factory=list)
    alive: bool = True  # 心跳是否还持有租约
    heartbeat_error: bool = False
    beats: int = 0
    released: list[str] = field(default_factory=list)

    async def claim(self, db: Any, kinds: list[str], limit: int, locked_by: str) -> Job | None:
        for job in self.pending:
            if job.kind in kinds:
                self.pending.remove(job)
                return replace(job, attempts=job.attempts + 1, locked_by=locked_by)
        return None

    async def heartbeat(self, db: Any, job: Job) -> bool:
        self.beats += 1
        if self.heartbeat_error:
            raise DatabaseUnavailable("元数据库不可用")
        return self.alive

    async def finish(self, tx: Any, job: Job, status: str, **kw: Any) -> bool:
        self.writes.append((status, job.id, kw))
        return True

    async def retry_later(self, tx: Any, job: Job, delay: timedelta, error: str) -> bool:
        self.writes.append(("retry", job.id, {"delay": delay, "error": error}))
        return True

    async def release_host(self, db: Any, host: str) -> int:
        self.released.append(host)
        return 0


class FakeDb:
    @asynccontextmanager
    async def in_tenant(self, tenant_id: uuid.UUID) -> AsyncIterator[Tx]:
        yield cast(Tx, SimpleNamespace())


@pytest.fixture
def fq(monkeypatch: pytest.MonkeyPatch) -> FakeQueue:
    fake = FakeQueue()
    module = SimpleNamespace(
        claim=fake.claim,
        heartbeat=fake.heartbeat,
        finish=fake.finish,
        retry_later=fake.retry_later,
        release_host=fake.release_host,
        LEASE=real_queue.LEASE,
        EXHAUSTED_MESSAGE=real_queue.EXHAUSTED_MESSAGE,
    )
    monkeypatch.setattr(executor_mod, "queue", module)
    return fake


def job(kind: str = "audit_anchor", attempts: int = 0, max_attempts: int = 4) -> Job:
    return Job(uuid.uuid4(), TENANT, kind, None, {}, attempts, max_attempts, "")


def make(registry: Registry, *, role: str = "worker", concurrency: int = 2, **kw: Any) -> Executor:
    return Executor(
        cast(Database, FakeDb()),
        registry,
        FrozenClock(),
        worker_id="host-a:1:abcd",
        role=role,
        concurrency=concurrency,
        tenant_limit=2,
        **kw,
    )


def registry_with(handler: Any, kind: str = "audit_anchor", **kw: Any) -> Registry:
    registry = Registry()
    registry.register(kind, handler, **kw)
    return registry


def statuses(fq: FakeQueue) -> list[str]:
    return [w[0] for w in fq.writes]


def test_success_writes_done_with_result_and_runs_followup_in_same_tx(fq: FakeQueue) -> None:
    seen: list[str] = []

    async def handler(ctx: JobContext) -> Mapping[str, Any]:
        return {"rows": 3}

    async def followup(tx: Tx, ctx: JobContext, status: str) -> None:
        seen.append(status)

    fq.pending.append(job())
    asyncio.run(make(registry_with(handler, followup=followup)).run_until_idle())
    assert fq.writes[0][0] == "done" and fq.writes[0][2]["result"] == {"rows": 3}
    assert seen == ["done"]


@pytest.mark.req("08:S-33")
@pytest.mark.parametrize(
    ("error", "expected"),
    [(JobFailed("配置错误"), "failed"), (JobNotNeeded("定义已停用"), "canceled")],
)
def test_handler_outcomes(fq: FakeQueue, error: Exception, expected: str) -> None:
    followups: list[str] = []

    async def handler(ctx: JobContext) -> None:
        raise error

    async def followup(tx: Tx, ctx: JobContext, status: str) -> None:
        followups.append(status)

    fq.pending.append(job())
    asyncio.run(make(registry_with(handler, followup=followup)).run_until_idle())
    assert statuses(fq) == [expected]
    assert fq.writes[0][2]["error"] == str(error)
    # 最终失败照常排下一次(08 §8.7 末条);已不需要的不排
    assert followups == (["failed"] if expected == "failed" else [])


@pytest.mark.req("08:S-33")
def test_retryable_failures_back_off_then_fail_on_the_fourth(fq: FakeQueue) -> None:
    async def handler(ctx: JobContext) -> None:
        raise RuntimeError("对方 503")

    registry = registry_with(handler)
    for attempts_before in (0, 1, 2, 3):
        fq.pending.append(job(attempts=attempts_before))
        asyncio.run(make(registry).run_until_idle())
    retries = [w for w in fq.writes if w[0] == "retry"]
    assert [w[2]["delay"] for w in retries] == [backoff(1), backoff(2), backoff(3)]
    assert [w[2]["delay"] for w in retries] == [
        timedelta(minutes=1),
        timedelta(minutes=5),
        timedelta(minutes=30),
    ]
    assert statuses(fq)[-1] == "failed"
    assert "RuntimeError" in fq.writes[-1][2]["error"]


@pytest.mark.req("08:S-33")
def test_job_retry_and_timeout_are_retryable(fq: FakeQueue) -> None:
    async def retry(ctx: JobContext) -> None:
        raise JobRetry("对方限流")

    async def slow(ctx: JobContext) -> None:
        await asyncio.sleep(5)

    fq.pending.append(job())
    asyncio.run(make(registry_with(retry)).run_until_idle())
    fq.pending.append(job())
    asyncio.run(make(registry_with(slow, timeout=timedelta(milliseconds=50))).run_until_idle())
    assert statuses(fq) == ["retry", "retry"]
    assert fq.writes[1][2]["error"].startswith("执行超过")


@pytest.mark.req("08:S-33")
def test_repeatedly_crashed_job_fails_without_running(fq: FakeQueue) -> None:
    ran: list[int] = []

    async def handler(ctx: JobContext) -> None:
        ran.append(1)

    fq.pending.append(job(attempts=4))  # 认领后 5 > 4
    asyncio.run(make(registry_with(handler)).run_until_idle())
    assert ran == []
    assert statuses(fq) == ["failed"]
    assert fq.writes[0][2]["error"] == real_queue.EXHAUSTED_MESSAGE


@pytest.mark.req("08:S-32")
def test_lost_lease_aborts_handler_and_writes_nothing(fq: FakeQueue) -> None:
    cancelled: list[bool] = []

    async def handler(ctx: JobContext) -> None:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(ctx.lease_lost.is_set())
            raise

    fq.pending.append(job())
    fq.alive = False
    asyncio.run(make(registry_with(handler), heartbeat_interval=0.02).run_until_idle())
    assert cancelled == [True]
    assert fq.writes == []


@pytest.mark.req("08:S-32")
def test_heartbeat_errors_count_as_lost_after_a_full_lease(
    fq: FakeQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(executor_mod, "LEASE_SECONDS", 0.1)
    # The queue is synthetic; drive only the executor's interval clock by its
    # actual failed heartbeat count. Do not alter the event loop's real clock.
    elapsed = (0.0, 0.03, 0.06, 0.1)
    monkeypatch.setattr(executor_mod, "time", SimpleNamespace(monotonic=lambda: elapsed[fq.beats]))
    cancelled: list[bool] = []

    async def handler(ctx: JobContext) -> None:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(ctx.lease_lost.is_set())
            raise

    fq.pending.append(job())
    fq.heartbeat_error = True
    asyncio.run(make(registry_with(handler), heartbeat_interval=0.03).run_until_idle())
    assert fq.writes == [] and fq.beats >= 2
    assert fq.beats == 3 and cancelled == [True]


@pytest.mark.req("08:S-32")
def test_first_heartbeat_error_after_scheduler_stall_loses_expired_lease(
    fq: FakeQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(executor_mod, "LEASE_SECONDS", 0.1)
    # A delayed first heartbeat can already be past the lease. Retrying just
    # to reach a minimum number of attempts would incorrectly extend it.
    elapsed = (0.0, 0.101)
    monkeypatch.setattr(executor_mod, "time", SimpleNamespace(monotonic=lambda: elapsed[fq.beats]))
    cancelled: list[bool] = []

    async def handler(ctx: JobContext) -> None:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(ctx.lease_lost.is_set())
            raise

    fq.pending.append(job())
    fq.heartbeat_error = True
    asyncio.run(make(registry_with(handler), heartbeat_interval=0.03).run_until_idle())
    assert fq.writes == [] and fq.beats == 1 and cancelled == [True]


def test_long_handler_keeps_lease_with_heartbeats(fq: FakeQueue) -> None:
    async def handler(ctx: JobContext) -> Mapping[str, Any]:
        await asyncio.sleep(0.15)
        ctx.ensure_lease()
        return {}

    fq.pending.append(job())
    asyncio.run(make(registry_with(handler), heartbeat_interval=0.03).run_until_idle())
    assert fq.beats >= 2 and statuses(fq) == ["done"]


@pytest.mark.req("08:S-32")
def test_shutdown_waits_then_abandons_without_writeback(fq: FakeQueue) -> None:
    """08 §8.8:停止认领、等在途任务;超过宽限仍未结束的取消且不写回,锁留给租约过期。"""
    events: list[str] = []

    async def quick(ctx: JobContext) -> None:
        await asyncio.sleep(0.01)

    async def stuck(ctx: JobContext) -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    registry = Registry()
    registry.register("audit_anchor", quick)
    registry.register("audit_verify", stuck)

    async def scenario() -> None:
        ex = make(registry, shutdown_grace=0.2, claim_interval=0.01)
        fq.pending.extend([job("audit_anchor"), job("audit_verify")])
        stop = asyncio.Event()
        runner = asyncio.create_task(ex.run(stop))
        await asyncio.sleep(0.05)
        fq.pending.append(job("audit_anchor"))  # 停机后不再认领
        stop.set()
        await runner
        assert ex.running_jobs == 0

    asyncio.run(scenario())
    assert statuses(fq) == ["done"]
    assert events == ["cancelled"]
    assert len(fq.pending) == 1


@pytest.mark.req("08:S-10")
@pytest.mark.req("14:14-21")
def test_embedded_executor_claims_only_the_listed_kinds_one_at_a_time(fq: FakeQueue) -> None:
    running: list[int] = []
    active = 0

    async def handler(ctx: JobContext) -> None:
        nonlocal active
        active += 1
        running.append(active)
        await asyncio.sleep(0.01)
        active -= 1

    registry = Registry()
    for kind in ("audit_anchor", "retention_cleanup", "file_ingest", "sync_run", "source_health"):
        registry.register(kind, handler)
    ex = make(registry, role="embedded", concurrency=8)
    assert ex.concurrency == 1
    assert ex.kinds == ["audit_anchor", "retention_cleanup", "source_health"]
    fq.pending.extend(job(k) for k in ("file_ingest", "audit_anchor", "sync_run", "source_health"))
    asyncio.run(ex.run_until_idle())
    assert max(running) == 1
    assert sorted(k.kind for k in fq.pending) == ["file_ingest", "sync_run"]


def test_worker_runs_concurrently_up_to_its_limit(fq: FakeQueue) -> None:
    peak = 0
    active = 0

    async def handler(ctx: JobContext) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1

    fq.pending.extend(job() for _ in range(5))
    asyncio.run(make(registry_with(handler), concurrency=2).run_until_idle())
    assert peak == 2 and statuses(fq) == ["done"] * 5


def test_recover_releases_this_hosts_jobs(fq: FakeQueue) -> None:
    async def handler(ctx: JobContext) -> None:
        return None

    asyncio.run(make(registry_with(handler)).recover())
    assert fq.released == ["host-a"]


def test_registry_rejects_unknown_and_duplicate_kinds() -> None:
    async def handler(ctx: JobContext) -> None:
        return None

    registry = Registry()
    with pytest.raises(ValueError):
        registry.register("nope", handler)
    registry.register("audit_anchor", handler)
    with pytest.raises(ValueError):
        registry.register("audit_anchor", handler)
    with pytest.raises(ValueError):
        registry.register("audit_verify", handler, timeout=timedelta(0))
    with pytest.raises(ValueError):
        Executor(
            cast(Database, FakeDb()),
            registry,
            FrozenClock(),
            worker_id="h:1:a",
            role="other",
            concurrency=1,
            tenant_limit=1,
        )


@pytest.mark.req("08:S-32")
def test_shutdown_during_claim_starts_no_further_claim(
    fq: FakeQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """停机信号到达正在等待数据库认领时,完成在途认领,但不能再开始下一次。"""
    calls: list[str] = []
    handled: list[uuid.UUID] = []

    async def handler(ctx: JobContext) -> None:
        handled.append(ctx.job.id)

    original_claim = fq.claim

    async def scenario() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        stop = asyncio.Event()

        async def delayed_claim(
            db: Any, kinds: list[str], limit: int, locked_by: str
        ) -> Job | None:
            calls.append(locked_by)
            if len(calls) == 1:
                entered.set()
                await release.wait()
            return await original_claim(db, kinds, limit, locked_by)

        monkeypatch.setattr("datafoundation.jobs.executor.queue.claim", delayed_claim)
        first, second = job(), job()
        fq.pending.extend([first, second])
        ex = make(registry_with(handler), claim_interval=0.01)
        runner = asyncio.create_task(ex.run(stop))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            stop.set()
            release.set()
            await asyncio.wait_for(runner, 1)
        finally:
            if not runner.done():
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
        assert handled == [first.id]
        assert fq.pending == [second]
        assert len(calls) == 1

    asyncio.run(scenario())
