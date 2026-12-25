"""任务种类与「谁能认领什么」(08 §2.7、§8.9;05 §2.3 `df_jobs_kind_check`)。

- `ALL_KINDS`:元数据库表约束 `df_jobs_kind_check` 允许的全部种类。
  期一基线 23 种、0014 前向新增 `audit_export_run`、0017 新增 `master_sync_schedule`;期四另加 4 种,
  届时在这里追加,表约束与本常量由 `tests/jobs` 对拍。
- `EMBEDDED_KINDS`:档 1 未部署 `df-worker`(`DF_JOBS_EMBEDDED=true`)时,`df-server`
  内嵌执行器**只**认领
  这些种类——**不写数据文件**的任务。以 08 §2.7「认领任务」一行为准(08:S-10、14:14-21),
  测试逐字解析该行与本常量对拍,不另写数目。`zens_event_apply` 是期四种类,期一的表约束里还没有,
  入队会被约束拒绝,列在这里只为与文档一行一致。
- 写数据文件的种类(`file_ingest`、`sync_run`、`model_run`…)只有 `df-worker` 认领(02 §3.1、HC-16)。
"""

from __future__ import annotations

from typing import Final

# 05 §2.3 `df_jobs_kind_check` 的顺序(08 §8.9 表)。
ALL_KINDS: Final[tuple[str, ...]] = (
    "sync_run",
    "model_run",
    "quality_check",
    "ontology_mirror",
    "lake_maintenance",
    "sync_key_scan",
    "master_sync",
    "master_sync_schedule",
    "source_discovery",
    "source_health",
    "file_ingest",
    "file_snapshot_migrate",
    "action_expire",
    "action_execute",
    "credential_rewrap",
    "export_run",
    "audit_export_run",
    "ai_catalog",
    "ai_api_spec",
    "ai_quality_suggest",
    "ai_embed",
    "subscription_send",
    "audit_anchor",
    "audit_verify",
    "retention_cleanup",
)

# 08 §2.7「认领任务」一行:内嵌执行器可认领的种类(三种维护任务 = 审计锚定、审计每日校验、保留清理)。
EMBEDDED_KINDS: Final[frozenset[str]] = frozenset(
    {
        "source_discovery",
        "source_health",
        "master_sync",
        "action_expire",
        "action_execute",
        "credential_rewrap",
        "export_run",
        "audit_export_run",
        "ai_catalog",
        "ai_api_spec",
        "ai_embed",
        "zens_event_apply",
        "audit_anchor",
        "audit_verify",
        "retention_cleanup",
    }
)

# 08 §8.5 `priority`:缺省 0;手动触发 10;维护类 −10。
PRIORITY_DEFAULT: Final = 0
PRIORITY_MANUAL: Final = 10
PRIORITY_MAINTENANCE: Final = -10


def is_known(kind: str) -> bool:
    return kind in ALL_KINDS


def embedded_may_claim(kind: str) -> bool:
    """内嵌执行器能不能认领这种任务(08 §2.7)。"""
    return kind in EMBEDDED_KINDS
