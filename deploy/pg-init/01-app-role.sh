#!/bin/sh
# 建运行期账号 df_app:非超级用户、不能绕过行级安全;表的授权由迁移完成(《05》)。
# DF_PG_APP_PASSWORD 由 init-env.sh 生成,只含十六进制字符,可安全写进 SQL。
set -eu
case "$DF_PG_APP_PASSWORD" in *[!0-9a-f]*|'') echo "DF_PG_APP_PASSWORD 须为十六进制串" >&2; exit 1;; esac
psql -v ON_ERROR_STOP=1 --username df_owner --dbname df <<SQL
CREATE ROLE df_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD '${DF_PG_APP_PASSWORD}';
-- 迁移检查 (d) 要以 df_app 身份试查(《05》§11);只授切换、不继承权限
GRANT df_app TO df_owner WITH INHERIT FALSE, SET TRUE;
REVOKE ALL ON DATABASE df FROM PUBLIC;
GRANT CONNECT ON DATABASE df TO df_app;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE EXTENSION IF NOT EXISTS vector;
SQL
