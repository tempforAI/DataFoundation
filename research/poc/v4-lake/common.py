"""V4 湖仓多租户实测的公共部分:元数据库与租户角色准备、DuckLake 挂载、会话锁定、文件统计。

布局(推荐方案 = 同一个 Postgres 库、每租户一个 schema + 一个只管该 schema 的库账号):
  库 df_meta
    schema lake_t1  ← 租户 t1 的 DuckLake 目录,属主 df_lake_t1
    schema lake_t2  ← 租户 t2 的 DuckLake 目录,属主 df_lake_t2
  数据文件 work/lake/<tenant>/
只服务于实测脚本,不是产品代码;输出里只出现相对本目录的路径。
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import duckdb
import psycopg

HERE = Path(__file__).resolve().parent
WORK = HERE / "work"
LAKE_ROOT = WORK / "lake"
EXT_DIR = WORK / "duckdb_ext"
RESULTS = HERE / "results"

# 明显的测试口令,仅用于本机 Docker 实测容器。
PG = dict(host="127.0.0.1", port=56432, user="postgres", password="dfpoc_test_only")
META_DB = "df_meta"
TENANTS = ("t1", "t2")


def rel(p: Path | str) -> str:
    return os.path.relpath(Path(p).resolve(), HERE)


def role(tenant: str) -> str:
    return f"df_lake_{tenant}"


def role_password(tenant: str) -> str:
    return f"dfpoc_lake_{tenant}_test_only"


def schema(tenant: str) -> str:
    return f"lake_{tenant}"


def data_path(tenant: str) -> Path:
    return LAKE_ROOT / tenant


def pg_admin(dbname: str = "postgres") -> psycopg.Connection:
    return psycopg.connect(dbname=dbname, autocommit=True, host=PG["host"], port=PG["port"],
                           user=PG["user"], password=PG["password"])


def reset_meta() -> None:
    """重建元数据库、租户角色与 schema,清空数据目录。可重复执行。"""
    with pg_admin() as c:
        c.execute(f"DROP DATABASE IF EXISTS {META_DB} WITH (FORCE)")
        for t in TENANTS:
            c.execute(f"DROP ROLE IF EXISTS {role(t)}")
        c.execute(f"CREATE DATABASE {META_DB}")
        c.execute(f"REVOKE ALL ON DATABASE {META_DB} FROM PUBLIC")
        for t in TENANTS:
            c.execute(f"CREATE ROLE {role(t)} LOGIN PASSWORD '{role_password(t)}'")
            c.execute(f"GRANT CONNECT ON DATABASE {META_DB} TO {role(t)}")
    with pg_admin(META_DB) as c:
        # PG15+ 默认 PUBLIC 已无 public schema 的 CREATE 权限,这里显式收紧,不依赖版本默认值
        c.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
        for t in TENANTS:
            c.execute(f"CREATE SCHEMA {schema(t)} AUTHORIZATION {role(t)}")
    shutil.rmtree(LAKE_ROOT, ignore_errors=True)
    for t in TENANTS:
        data_path(t).mkdir(parents=True)


def ensure_extensions() -> None:
    """首次运行把扩展装到 work/duckdb_ext(需联网);之后离线 LOAD。"""
    EXT_DIR.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(config={"extension_directory": str(EXT_DIR)})
    for ext in ("postgres", "ducklake"):
        con.execute(f"INSTALL {ext}")
    con.close()


def new_duck(threads: int = 2, memory_limit: str = "512MB") -> duckdb.DuckDBPyConnection:
    """按方案基线建实例:关自动安装/加载,先 LOAD 再降线程(见 V3 结果)。"""
    con = duckdb.connect(config={"extension_directory": str(EXT_DIR),
                                 "autoinstall_known_extensions": False,
                                 "autoload_known_extensions": False})
    con.execute("LOAD postgres")
    con.execute("LOAD ducklake")
    con.execute(f"SET threads={threads}")
    con.execute(f"SET memory_limit='{memory_limit}'")
    tmp = WORK / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    con.execute(f"SET temp_directory='{tmp}'")
    return con


def lake_uri(tenant: str, as_admin: bool = False) -> str:
    user, pwd = (PG["user"], PG["password"]) if as_admin else (role(tenant), role_password(tenant))
    return f"ducklake:postgres:host={PG['host']} port={PG['port']} dbname={META_DB} user={user} password={pwd}"


def attach_lake(con: duckdb.DuckDBPyConnection, tenant: str, alias: str = "lake",
                as_admin: bool = False, extra: str = "") -> float:
    """挂载租户湖仓,返回耗时(秒)。默认用该租户自己的库账号。"""
    t = time.perf_counter()
    con.execute(f"ATTACH '{lake_uri(tenant, as_admin)}' AS {alias} "
                f"(DATA_PATH '{data_path(tenant)}/', METADATA_SCHEMA '{schema(tenant)}'{extra})")
    return time.perf_counter() - t


def lockdown(con: duckdb.DuckDBPyConnection, tenant: str) -> None:
    """方案的会话安全基线:只放行本租户数据目录 → 关外部访问 → 锁配置。顺序不能反。"""
    con.execute(f"SET allowed_directories = ['{data_path(tenant)}/', '{WORK / 'tmp'}/']")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")


def disk_files(tenant: str) -> dict:
    """数据目录里的 Parquet 文件数与字节数(含已失效、待清理的文件)。"""
    n = size = 0
    for root, _, files in os.walk(data_path(tenant)):
        for f in files:
            if f.endswith(".parquet"):
                n += 1
                size += os.path.getsize(os.path.join(root, f))
    return {"files": n, "mb": round(size / 2**20, 2)}


def live_files(con: duckdb.DuckDBPyConnection, table: str, alias: str = "lake") -> dict:
    """当前快照下表引用的数据文件与删除文件(元数据口径)。"""
    rows = con.execute(f"SELECT data_file_size_bytes, delete_file "
                       f"FROM ducklake_list_files('{alias}', '{table}')").fetchall()
    return {"data_files": len(rows), "delete_files": sum(1 for r in rows if r[1]),
            "data_mb": round(sum(r[0] for r in rows) / 2**20, 2)}


def metadata_footprint(tenant: str) -> dict:
    """该租户 schema 在 Postgres 里的表数与总占用(含索引、TOAST)。"""
    with pg_admin(META_DB) as c:
        n, size = c.execute("""
            SELECT count(*), coalesce(sum(pg_total_relation_size(format('%%I.%%I', schemaname, tablename)))::bigint, 0)
            FROM pg_tables WHERE schemaname = %s""", (schema(tenant),)).fetchone()
    return {"tables": n, "kb": round(size / 1024, 1)}
