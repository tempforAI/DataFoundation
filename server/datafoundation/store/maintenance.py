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

宽限 1 天【假设】:每日校验只重算保留期内的锚定(05 §10「未过期的锚定」),一个锚定批次可能跨过被删的
边界(锚定比行晚最多几分钟,执行器停摆时更久);多留一天,被删的行对应的锚定一定已在校验窗口之外。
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
from datafoundation.store.errors import translate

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
    admin_dsn: Secret, *, access_log_retention_days: int, now: datetime
) -> PlatformReport:
    """执行一次平台维护。`now` 来自注入时钟;分区按 UTC 月份切分(0009_audit)。"""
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
            got = await conn.fetchval(
                "SELECT pg_try_advisory_xact_lock(df.advisory_key($1))", LOCK_NAME
            )
            if not got:
                return PlatformReport(skipped=True)
            return await _run(conn, access_log_retention_days, now)
    except Exception as exc:
        raise translate(exc) from exc
    finally:
        await conn.close()


async def _run(conn: asyncpg.Connection, retention_days: int, now: datetime) -> PlatformReport:
    created = await conn.fetchval("SELECT df.ensure_access_log_partitions($1)", MONTHS_AHEAD)
    access_cutoff = now - timedelta(days=retention_days) - GRACE
    dropped = await conn.fetchval("SELECT df.drop_access_log_partitions_before($1)", access_cutoff)
    default_rows = await conn.fetchval("SELECT count(*) FROM df.access_log_default")
    audit_cutoff = now - AUDIT_RETENTION - GRACE
    audit = await conn.execute("DELETE FROM df.audit_log WHERE occurred_at < $1", audit_cutoff)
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
