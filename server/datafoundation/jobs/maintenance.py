"""档 1 维护任务的排程与处理函数(14 §8.4;08 §8.2、§8.9;15 T-21)。

三种每租户的周期任务(worker 或档 1 内嵌执行器认领,08 §2.7):

- `audit_anchor`:每 5 分钟;幂等键 `audit_anchor:<tenant_id>:<计划时刻 UTC>`;
  操作审计与访问审计各锚定一次(`audit.anchor.anchor_tenant`)。
- `audit_verify`:每天 05:00;幂等键 `audit_verify:<tenant_id>:<YYYY-MM-DD>`;
  两种审计的链各校验一次(`audit.anchor.verify_tenant`)。
- `retention_cleanup`:每天 04:45;幂等键 `retention:<tenant_id>:<YYYY-MM-DD>`;
  执行 `jobs.retention.RULES`。
时刻按业务时区,幂等键写法见 08 §8.9。

排程按 08 §8.2 的「下一次」写法:每个租户每种只有一条排着的下一次任务(`run_at` 即下一次触发);
任务写终态的同一个事务里排下一次(`followup`,成功与最终失败都排——08 §8.7 末条「维护任务照常排次日」);
执行器启动时与之后每小时,给缺少下一次的租户补排(`ensure_periodic`)。停机错过多次时,
取出的是已过期的那
一条,只补跑一次,下一次从「现在」往后算。

平台维护(`df_owner`,每天 04:30)不是任务种类(05 §14.1、08 §8.9 末条):`PlatformMaintenance` 在执行器
所在进程里按时调用 `store.maintenance.run_platform_maintenance`,进程启动时先跑一次;同时以 `df_app`
删两张
平台表的过期行(`retention.PLATFORM_RULES`)。

业务时区:取该租户组织快照里的时区,没有则取配对结果 `zens_link.timezone`,都没有按 UTC【假设:未配对、
未同步快照时没有业务时区可用;维护任务的时刻只影响「几点跑」,不影响正确性】。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from datafoundation.ai.reservation_cleanup import recover_reservations
from datafoundation.audit import anchor
from datafoundation.clock import Clock
from datafoundation.config import Secret
from datafoundation.gateway.exports.retention import cleanup_exports
from datafoundation.jobs import queue, retention, schedule
from datafoundation.jobs.errors import JobRetry
from datafoundation.jobs.kinds import PRIORITY_MAINTENANCE
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database, Tx
from datafoundation.store.maintenance import PlatformReport, run_platform_maintenance

log = logging.getLogger(__name__)

AUDIT_RETENTION_DAYS = 400  # 05 §14.1 audit_log
PLATFORM_CRON = "30 4 * * *"  # 14 §8.4 访问审计保留清理 04:30
REFILL_INTERVAL = timedelta(hours=1)  # 08 §8.2 每小时补排


def _utc_key(at: datetime) -> str:
    return at.strftime("%Y%m%dT%H%MZ")


@dataclass(frozen=True)
class Periodic:
    kind: str
    cron: str
    key: Callable[[UUID, datetime, ZoneInfo], str]  # (租户, 计划时刻 UTC, 业务时区) → 幂等键


PERIODIC: tuple[Periodic, ...] = (
    Periodic("audit_anchor", "*/5 * * * *", lambda t, at, z: f"audit_anchor:{t}:{_utc_key(at)}"),
    Periodic(
        "audit_verify",
        "0 5 * * *",
        lambda t, at, z: f"audit_verify:{t}:{at.astimezone(z):%Y-%m-%d}",
    ),
    Periodic(
        "retention_cleanup",
        "45 4 * * *",
        lambda t, at, z: f"retention:{t}:{at.astimezone(z):%Y-%m-%d}",
    ),
)
_BY_KIND = {p.kind: p for p in PERIODIC}


async def tenant_zone(tx: Tx, tenant_id: UUID) -> ZoneInfo:
    name = await tx.fetchval(
        """SELECT coalesce((SELECT timezone FROM df.org_snapshots WHERE tenant_id = $1),
                           (SELECT timezone FROM df.zens_link WHERE id = 1))""",
        tenant_id,
    )
    return schedule.business_zone(name)


async def schedule_next(
    tx: Tx, tenant_id: UUID, periodic: Periodic, zone: ZoneInfo, after: datetime
) -> UUID | None:
    """排严格晚于 `after` 的下一次;同一计划时刻的幂等键相同,重复排无效果。"""
    fire = schedule.next_fire(periodic.cron, zone, after)
    return await queue.enqueue(
        tx,
        tenant_id=tenant_id,
        kind=periodic.kind,
        idempotency_key=periodic.key(tenant_id, fire, zone),
        payload={"scheduled_at": fire.isoformat()},
        run_at=fire,
        priority=PRIORITY_MAINTENANCE,
    )


async def ensure_periodic(db: Database, clock: Clock) -> int:
    """给缺少「下一次」的活跃租户补排(08 §8.2);返回新排的条数。"""
    async with db.platform() as tx:
        tenants = await tx.fetch("SELECT id FROM df.list_tenants() WHERE status = 'active'")
    created = 0
    for row in tenants:
        tenant_id: UUID = row["id"]
        async with db.in_tenant(tenant_id) as tx:
            # 多实例同时补排:同一租户串行,避免两边算出不同的「下一次」各排一条。
            await tx.execute(
                "SELECT pg_advisory_xact_lock(df.advisory_key($1))", f"jobs_schedule:{tenant_id}"
            )
            zone = await tenant_zone(tx, tenant_id)
            for periodic in PERIODIC:
                queued = await tx.fetchval(
                    """SELECT EXISTS (SELECT 1 FROM df.df_jobs
                        WHERE tenant_id = $1 AND kind = $2 AND status IN ('pending', 'running'))""",
                    tenant_id,
                    periodic.kind,
                )
                if not queued and await schedule_next(tx, tenant_id, periodic, zone, clock.now()):
                    created += 1
    return created


async def _followup(tx: Tx, ctx: JobContext, status: str) -> None:
    """写终态的同一事务里排下一次(08 §8.2)。以计划时刻与现在两者较晚者为起点:只补跑一次。"""
    del status
    periodic = _BY_KIND[ctx.job.kind]
    zone = await tenant_zone(tx, ctx.job.tenant_id)
    after = ctx.clock.now()
    planned = ctx.job.payload.get("scheduled_at")
    if isinstance(planned, str):
        after = max(after, datetime.fromisoformat(planned))
    await schedule_next(tx, ctx.job.tenant_id, periodic, zone, after)


# ------------------------------------------------------------------ 处理函数


async def _audit_anchor(ctx: JobContext) -> Mapping[str, Any]:
    rows: dict[str, int] = {}
    for log_kind in ("operation", "access"):
        ctx.ensure_lease()
        made = await anchor.anchor_tenant(ctx.db, ctx.job.tenant_id, ctx.clock, log_kind)
        rows[log_kind] = made.row_count if made else 0
    return {"anchored_rows": rows}


def _audit_verify(access_retention_days: int) -> Callable[[JobContext], Any]:
    async def handler(ctx: JobContext) -> Mapping[str, Any]:
        statuses: dict[str, str] = {}
        days = {"operation": AUDIT_RETENTION_DAYS, "access": access_retention_days}
        for log_kind, retention_days in days.items():
            ctx.ensure_lease()
            result = await anchor.verify_tenant(
                ctx.db,
                ctx.job.tenant_id,
                ctx.clock,
                log_kind=log_kind,
                retention_days=retention_days,
            )
            statuses[log_kind] = result.status
        if "error" in statuses.values():
            # 校验本身出错(不是发现篡改):按可重试失败;mismatch 是校验成功地发现了问题,
            # 告警已在日志里。
            raise JobRetry("审计校验执行出错")
        return {"status": statuses}

    return handler


async def _retention_cleanup(
    ctx: JobContext, *, export_root: Path | None = None
) -> Mapping[str, Any]:
    async with ctx.tenant() as tx:
        if not await tx.fetchval(
            "SELECT pg_try_advisory_xact_lock_shared(df.advisory_key($1))", "df_backup"
        ):
            return {"skipped": "backup_in_progress"}
        counts = await retention.apply(tx, retention.RULES, ctx.clock.now())
        expired_ai = await recover_reservations(tx)
        if expired_ai:
            counts["ai_usage_reservations"] = expired_ai
    report: dict[str, Any] = {"deleted": {k: v for k, v in counts.items() if v}}
    if export_root is not None:
        totals: dict[str, int] = {}
        # A dedicated worker only; each small batch holds its own tenant/backup
        # lock. Do not loop unboundedly or turn failed identity checks into deletions.
        for _ in range(20):
            ctx.ensure_lease()
            async with ctx.tenant() as tx:
                batch = await cleanup_exports(tx, export_root, ctx.job.tenant_id)
            for key, count in batch.items():
                totals[key] = totals.get(key, 0) + count
            if (
                batch["skipped"]
                or batch["failed"]
                or (batch["deleted"] < 5 and batch["orphan"] < 5 and batch["rows"] < 500)
            ):
                break
        report["exports"] = totals
    return report


def register(
    registry: Registry, *, access_log_retention_days: int, export_root: Path | None = None
) -> None:
    """把三种维护任务登记到执行器(worker 与内嵌执行器都登记,08 §2.7)。"""
    registry.register(
        "audit_anchor", _audit_anchor, timeout=timedelta(minutes=4), followup=_followup
    )
    registry.register(
        "audit_verify",
        _audit_verify(access_log_retention_days),
        timeout=timedelta(hours=1),
        followup=_followup,
    )

    async def cleanup(ctx: JobContext) -> Mapping[str, Any]:
        return await _retention_cleanup(ctx, export_root=export_root)

    registry.register(
        "retention_cleanup", cleanup, timeout=timedelta(minutes=30), followup=_followup
    )


# ------------------------------------------------------------------ 平台维护


class PlatformMaintenance:
    """每天 04:30(部署的业务时区)执行一次平台维护;进程启动后的第一次调用立即执行。"""

    def __init__(
        self, db: Database, admin_dsn: Secret, clock: Clock, *, access_log_retention_days: int
    ) -> None:
        self.db = db
        self.admin_dsn = admin_dsn
        self.clock = clock
        self.retention_days = access_log_retention_days
        self.next_at: datetime | None = None

    async def _zone(self) -> ZoneInfo:
        async with self.db.platform() as tx:
            name = await tx.fetchval("SELECT timezone FROM df.zens_link WHERE id = 1")
        return schedule.business_zone(name)

    async def tick(self) -> bool:
        """到点就执行;返回是否执行了。"""
        now = self.clock.now()
        if self.next_at is not None and now < self.next_at:
            return False
        await self.run_once(now)
        self.next_at = schedule.next_fire(PLATFORM_CRON, await self._zone(), now)
        return True

    async def run_once(self, now: datetime) -> PlatformReport:
        report = await run_platform_maintenance(
            self.admin_dsn,
            runtime_db=self.db,
            access_log_retention_days=self.retention_days,
            now=now,
        )
        async with self.db.platform() as tx:
            counts = await retention.apply(tx, retention.PLATFORM_RULES, now)
        log.info(
            "jobs.platform_maintenance",
            extra={"report": vars(report), "platform_deleted": counts},
        )
        if report.default_partition_rows:
            # 0009_audit:默认分区正常永远为空;有行说明分区没提前建好。
            log.error(
                "audit.access_log.default_partition_used",
                extra={"rows": report.default_partition_rows},
            )
        return report
