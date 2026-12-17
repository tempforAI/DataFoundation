CREATE TABLE IF NOT EXISTS df.df_schema_migrations (
  version      text PRIMARY KEY CHECK (version ~ '^[0-9]{4}_[a-z0-9_]+$'),   -- 文件名去掉 .sql
  sha256       text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),             -- 文件原始字节的 SHA-256
  applied_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
  app_version  text NOT NULL
);
REVOKE ALL ON df.df_schema_migrations FROM PUBLIC;
