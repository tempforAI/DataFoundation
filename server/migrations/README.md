# 元数据库迁移

- 文件:`server/migrations/NNNN_<域>.sql`(《05》§1、《14》§7.2);首版由《05》第 2–10 节的 9 个按域基线组成。
- 只前进、不改历史文件:已执行文件的 SHA-256 记在 `df.df_schema_migrations(version, sha256, applied_at, app_version)`,
  摘要不符或库版本高于程序时拒绝启动(《14》§7.2、`05:05-07`)。
- 执行者:`df-server` 启动时以 `DF_DB_ADMIN_URL` 在咨询锁 `df_migrate` 下执行(执行器由 P1-03 建立)。
- 本目录由 P1-02 建立为空目录;迁移文件随 P1-03 及之后的包加入。
