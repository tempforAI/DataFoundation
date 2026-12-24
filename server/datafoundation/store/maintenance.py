"""平台维护:以属主账号 `df_owner`(`DF_DB_ADMIN_URL`)执行的每日清理(05 §1.5 末段、§14.1;14 §8.4)。

为什么要属主账号:访问审计与操作审计是只增表,`df_app` 没有 `UPDATE`/`DELETE`(15 T-21 第 1 条、05 §11
检查 c);
访问审计按月分区,建与删分区的两个函数只授给属主(`df.ensure_access_log_partitions`、
`df.drop_access_log_partitions_before`,0009_audit)。本文件与迁移执行器一样,是 store
里以属主连接的地方
(架构守卫 `pg-connect`:元数据库连接只在 store)。调度在 `jobs.maintenance`(每天 04:30 业务时区,
进程启动时
也跑一次,保证停机几个月后分区仍提前建好)。

一次执行(一个事务;多实例时以咨询锁 `df_platform_maint` 只让一个执行,取不到即跳过——每一步都是幂等的):
1. 提前建好当月起 3 个月的访问审计分区(新分区自带 RLS 与标准策略,05 §11 检查 a、b);
2. 删上界早于「现在 − `DF_ACCESS_LOG_RETENTION_DAYS` − 宽限 1 天」的整月分区(07 §26.2);
3. 统计默认分区里的行(正常为 0;有行说明分区没提前建好,调用方写 ERROR 日志告警,0009 注释);
4. 操作审计、完整性校验记录 400 天(05 §14.1、14 §3.4【假设】),AI 用量 400 天(10 §2.6)。

宽限 1 天【假设】:正常情况下给锚定与日志的时间差留余量。停摆恢复后锚定可能比日志晚很多,
所以清理时另外保留仍处于校验窗口的锚定所覆盖的行/整月分区，直至该锚定退出校验窗口。
锚定表 `audit_anchors` **不删**【假设】:校验从第一条锚定接链(首条 `prev_digest` 为空),
删掉最早的锚定会让
链头对不上;锚定行很小(每租户每 5 分钟至多两行)。05 §14.1 写「随对应审计一并删」,待校验支持从任意
链头接起后再删(见 P1-05 日志与待决清单)。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

import asyncpg

from datafoundation.config import Secret
from datafoundation.store.db import Database, Tx
from datafoundation.store.errors import StoreError, translate
from datafoundation.store.selfcheck import SelfCheckFailed, check_admin_connection

log = logging.getLogger(__name__)

LOCK_NAME = "df_platform_maint"  # 05 §1.10
GRACE = timedelta(days=1)
AUDIT_RETENTION = timedelta(days=400)  # 05 §14.1 audit_log、ai_usage
MONTHS_AHEAD = 3
CONNECT_TIMEOUT = 10.0
COMMAND_TIMEOUT = 600.0  # 删整月分区与大批旧审计行;单条语句上限 10 分钟


@dataclass(frozen=True)
class PlatformReport:
    skipped: bool = False  # 另一个实例正在执行
    partitions_created: int = 0
    partitions_dropped: int = 0
    default_partition_rows: int = 0
    audit_rows_deleted: int = 0
    integrity_checks_deleted: int = 0
    ai_usage_deleted: int = 0


def _count(status: str) -> int:
    return int(status.rsplit(" ", 1)[-1])


async def run_platform_maintenance(
    admin_dsn: Secret, *, runtime_db: Database, access_log_retention_days: int, now: datetime
) -> PlatformReport:
    """执行一次平台维护。`now` 来自注入时钟;分区按 UTC 月份切分(0009_audit)。"""
    if runtime_db is None:
        raise StoreError("平台维护必须提供运行期元数据库连接")
    try:
        conn = await asyncpg.connect(
            admin_dsn.reveal(),
            timeout=CONNECT_TIMEOUT,
            command_timeout=COMMAND_TIMEOUT,
            server_settings={"application_name": "df-maintenance"},
        )
    except Exception as exc:
        raise translate(exc) from exc
    try:
        async with conn.transaction():
            # Re-check the new physical admin connection before any maintenance
            # writes or DDL. Startup validation cannot prove a later connection.
            await check_admin_connection(Tx(conn), runtime_db)
            got = await conn.fetchval(
                "SELECT pg_try_advisory_xact_lock(df.advisory_key($1))", LOCK_NAME
            )
            if not got:
                return PlatformReport(skipped=True)
            return await _run(conn, access_log_retention_days, now)
    except SelfCheckFailed as exc:
        # Runtime chores already retry StoreError; fail closed without exposing DSNs.
        raise StoreError(f"平台维护拒绝目标库: {exc.reason}") from None
    except Exception as exc:
        raise translate(exc) from exc
    finally:
        await conn.close()


async def _run(conn: asyncpg.Connection, retention_days: int, now: datetime) -> PlatformReport:
    # The anchor readers hold table locks until their anchor is published.
    # Lock the log tables before deciding what can be pruned; otherwise an
    # anchor may publish between the retention query and the deletion/drop.
    # Do not wait behind active readers/writers (which may hold advisory locks);
    # the runtime retries maintenance failures rather than creating lock cycles.
    await conn.execute("LOCK TABLE df.audit_log, df.access_log IN ACCESS EXCLUSIVE MODE NOWAIT")
    created = await conn.fetchval("SELECT df.ensure_access_log_partitions($1)", MONTHS_AHEAD)
    access_since = now - timedelta(days=retention_days)
    access_cutoff = access_since - GRACE
    # Partitions are dropped whole. Do not drop the month containing the
    # earliest retained access row needed to recompute a current anchor.
    protected_access = await conn.fetchval(
        """SELECT min(l.occurred_at) FROM df.access_log AS l
            WHERE l.occurred_at < $1 AND EXISTS (
                SELECT 1 FROM df.audit_anchors AS a
                 WHERE a.tenant_id = l.tenant_id AND a.log_kind = 'access'
                   AND l.seq BETWEEN a.from_seq AND a.to_seq AND a.anchored_at >= $2
            )""",
        access_cutoff,
        access_since - GRACE,
    )
    if protected_access is not None:
        access_cutoff = min(access_cutoff, protected_access)
    dropped = await conn.fetchval("SELECT df.drop_access_log_partitions_before($1)", access_cutoff)
    default_rows = await conn.fetchval("SELECT count(*) FROM df.access_log_default")
    audit_since = now - AUDIT_RETENTION
    audit_cutoff = audit_since - GRACE
    audit = await conn.execute(
        """DELETE FROM df.audit_log AS l WHERE l.occurred_at < $1 AND NOT EXISTS (
             SELECT 1 FROM df.audit_anchors AS a
              WHERE a.tenant_id = l.tenant_id AND a.log_kind = 'operation'
                AND l.seq BETWEEN a.from_seq AND a.to_seq AND a.anchored_at >= $2
           )""",
        audit_cutoff,
        audit_since - GRACE,
    )
    checks = await conn.execute(
        "DELETE FROM df.audit_integrity_checks WHERE checked_at < $1", audit_cutoff
    )
    usage = await conn.execute(
        "DELETE FROM df.ai_usage WHERE created_at < $1", now - AUDIT_RETENTION
    )
    return PlatformReport(
        partitions_created=int(created),
        partitions_dropped=int(dropped),
        default_partition_rows=int(default_rows),
        audit_rows_deleted=_count(audit),
        integrity_checks_deleted=_count(checks),
        ai_usage_deleted=_count(usage),
    )
