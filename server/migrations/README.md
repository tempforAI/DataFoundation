# 元数据库迁移

- 文件:`server/migrations/NNNN_<域>.sql`(《05》§1、《14》§7.2);首版由《05》第 2–10 节的 9 个按域基线组成
  (`0001_tenancy` … `0009_audit`),内容就是《05》各节 sql 代码块按顺序拼接(块间空一行),
  `tests/migrations/test_doc_contract.py` 逐字比对;改表结构必须两边同改。前向修复 `0010_jobs_recovery.sql`、`0011_audit_anchor_order.sql`、`0012_master_sync_identity.sql`、`0013_ai_usage_reservations.sql`、`0014_audit_export_kind.sql`、`0015_source_object_identity.sql`、`0016_agent_result_watermarks.sql`、`0017_master_sync_schedule.sql`、`0018_key_epoch_fence.sql`（初始旧状态未验证，不启轮换）、`0019_quality_binding.sql`（历史结果未绑定，不证明当前质量）、`0020_lake_provision_attempt.sql`（owner-only 新开通尝试，不自动 active）、`0021_sync_initial_attempt.sql`（首次运行只增开始日记，不发布结果）、`0022_initial_publication_receipt.sql`（真实保留首次元数据发布同事务历史回执，只增、无回填、不证明后续 current native/授权）的完整 DDL 分别见《05》§10B、§10C、§10D、§10E、§10F、§10G、§10H、§10I、§10J、§10K、§10L、§10M、§10N;期四文件原拟编号 0010,因前向修复顺延至 `0023_enterprise.sql`,本期不建。
- 不在基线里的两段 SQL 由执行器自带(`server/datafoundation/store/sql/`):`schema_migrations.sql`(《05》§2.2 末)
  与 `selfcheck.sql`(《05》§11 可验证检查,全部文件执行后、提交前运行)。
- 只前进、不改历史文件:已执行文件的 SHA-256 记在 `df.df_schema_migrations(version, sha256, applied_at, app_version)`,
  摘要不符或库版本高于程序时拒绝启动(《14》§7.2、`05:05-07`)。
- 执行者:`df-server` 启动时以 `DF_DB_ADMIN_URL` 在咨询锁 `df_migrate` 下执行(`datafoundation.store.migrate`,P1-03);
  全部待执行文件在一个事务里;`df-worker` 只核对,没到位最多等 10 分钟。
- 前提(《14》§2.4 `01-app-role.sh`):角色 `df_app` 已建且属性合格;`GRANT df_app TO df_owner WITH INHERIT FALSE, SET TRUE`;
  有 pgvector 时 `CREATE EXTENSION vector` 已由初始化脚本执行(没有时 0007 跳过 `ai_embeddings`)。
