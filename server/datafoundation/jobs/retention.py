"""保留清理规则:任务 `retention_cleanup` 在租户事务里以 `df_app` 删可变表的过期行
(05 §14.1、14 §8.4)。

05 §14.1 把清理分成两种执行身份,这里只管第一种:
- **`retention_cleanup` 任务**(每租户每天 04:45 业务时区,`df_app`,租户事务,RLS 生效)——本文件;
- **平台维护**(每天 04:30,`df_owner`,只增表与访问审计分区)——`store.maintenance`,由
  `jobs.maintenance` 调度。

每条规则一句 `DELETE`,参数 `$1` 是执行时刻(注入时钟,02 §12 存储一律 UTC)。规则只收「按时间删行、
不碰文件、不牵涉别的表的状态」的表;下列表的清理有业务前提,由所属的包在这里追加规则(只追加,
不改已有行):
- `action_runs` 与封存参数(`sealed_secrets` 终态 7 天后删,P1-13);
- `exports` 文件与行、`file_versions` 原文件、暂存表(要删文件,`df-worker`,P1-12、期二);
- `source_discoveries` 每源留最近 5 批、已删除 `sources` 30 天后物理清理(P1-11);
- `zens_jwks_keys`(不在主程序 JWKS 里 24 小时后,平台表,P1-06);期四各表(`0010_enterprise.sql`)。
平台表(无 `tenant_id`)里按时间删的 `sso_login_states`、`df_worker_heartbeats` 在平台维护里以
`df_app` 删(`PLATFORM_RULES`)。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from datafoundation.store import Tx


@dataclass(frozen=True)
class Rule:
    table: str
    sql: str  # 一句 DELETE,$1 = 执行时刻
    ref: str  # 依据(05 §14.1 的行)


def _rule(table: str, where: str, ref: str) -> Rule:
    # 表名与条件都是本文件常量,不拼外部输入。`$1 - interval` 里参数类型推不出来
    # (Postgres 报 42883),统一显式标成 timestamptz。
    where = where.replace("$1", "$1::timestamptz")
    return Rule(table, f"DELETE FROM df.{table} WHERE {where}", ref)  # noqa: S608


RULES: tuple[Rule, ...] = (
    # 任务队列:终态 30 天后(14 §8.4「任务队列清理」随保留清理执行,不另设种类)
    _rule(
        "df_jobs",
        "status IN ('done','failed','canceled') AND finished_at < $1 - interval '30 days'",
        "05 §14.1 df_jobs;14 §8.4【假设】",
    ),
    _rule(
        "web_sessions",
        "coalesce(ended_at, least(idle_expires_at, absolute_expires_at)) < $1 - interval '7 days'",
        "05 §14.1 web_sessions【假设】",
    ),
    _rule("zens_used_jti", "exp < $1 - interval '60 seconds'", "05 §14.1;03 §13.1"),
    _rule("notifications", "created_at < $1 - interval '90 days'", "05 §14.1【假设】"),
    *(
        _rule(t, "finished_at < $1 - interval '90 days'", "05 §14.1;08 §6.10")
        for t in ("sync_runs", "model_runs", "mirror_runs", "master_sync_runs")
    ),
    _rule("quality_results", "finished_at < $1 - interval '180 days'", "05 §14.1;08 §10.3"),
    _rule("lake_maintenance_runs", "finished_at < $1 - interval '90 days'", "05 §14.1【假设】"),
    _rule("ask_sessions", "last_turn_at < $1 - interval '90 days'", "05 §14.1;10 §6"),
    _rule("semantic_trials", "created_at < $1 - interval '30 days'", "05 §14.1;09 §8"),
    _rule("ai_drafts", "expires_at < $1", "05 §14.1;10 §6"),
    _rule(
        "ai_suggestions",
        "status <> 'pending' AND decided_at < $1 - interval '90 days'",
        "05 §14.1【假设】",
    ),
    _rule("draft_packages", "expires_at < $1 - interval '24 hours'", "05 §14.1;11 §11"),
    _rule("agent_results", "expires_at < $1", "05 §14.1;11 §5"),
    _rule("user_attribute_values", "orphaned_at < $1 - interval '30 days'", "05 §14.1;07 §8.2"),
    _rule("tenant_egress_rules", "expires_at < $1 - interval '30 days'", "05 §14.1;06 §10.4"),
    _rule("app_keys", "revoked_at < $1 - interval '400 days'", "05 §14.1【假设】"),
    _rule(
        "data_api_usage_daily",
        "day < ($1 - interval '400 days')::date",
        "05 §14.1【假设】",
    ),
)

PLATFORM_RULES: tuple[Rule, ...] = (
    _rule("sso_login_states", "expires_at < $1", "05 §14.1;03 §13.7"),
    _rule("df_worker_heartbeats", "beat_at < $1 - interval '1 day'", "05 §14.1【假设】"),
)


async def apply(tx: Tx, rules: tuple[Rule, ...], now: datetime) -> dict[str, int]:
    """逐条执行;返回每张表删了多少行(写进任务 `result`)。"""
    counts: dict[str, int] = {}
    for rule in rules:
        status = await tx.execute(rule.sql, now)
        counts[rule.table] = counts.get(rule.table, 0) + int(status.rsplit(" ", 1)[-1])
    return counts
