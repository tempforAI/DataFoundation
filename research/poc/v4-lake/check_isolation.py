"""V4-1/2 每租户独立目录与隔离。

1. 同一个 Postgres 库里每租户一个 schema(DuckLake 的 METADATA_SCHEMA 参数),对照「每租户独立库」。
2. 租户 t1 的会话只挂 t1 的目录,在三种模式下逐条尝试越权,记录成败与原样报错:
   - 未锁定 + 租户库账号
   - 锁定 + 租户库账号(推荐)
   - 锁定 + 共用管理员账号(对照:库账号不分租户时会怎样)
   「锁定」= allowed_directories 只放行本租户目录 → enable_external_access=false → lock_configuration=true。
3. 凭证在报错里是否回显:连接串直接带口令 vs CREATE SECRET + META_SECRET。
"""

from __future__ import annotations

import json
import time

import duckdb

from common import (
    HERE,
    META_DB,
    PG,
    RESULTS,
    TENANTS,
    WORK,
    attach_lake,
    data_path,
    lake_uri,
    lockdown,
    metadata_footprint,
    new_duck,
    pg_admin,
    rel,
    reset_meta,
    role,
    role_password,
    schema,
)

ALT_DB = "df_lake_alt"  # 「每租户独立库」对照方案用的库


def _clean(msg: str) -> str:
    """报错原文去掉本机绝对路径,只留第一行。"""
    return msg.replace(str(HERE), ".").splitlines()[0][:300]


def seed_tenants() -> None:
    for t in TENANTS:
        con = new_duck()
        attach_lake(con, t)
        con.execute(f"CREATE TABLE lake.secret_{t} AS SELECT range AS id, 'data of {t}' AS v FROM range(1000)")
        con.close()


def schema_per_tenant_evidence() -> dict:
    with pg_admin(META_DB) as c:
        owners = dict(c.execute("SELECT nspname, pg_get_userbyid(nspowner) FROM pg_namespace "
                                "WHERE nspname LIKE 'lake_%'").fetchall())
    return {"schemas": owners, "footprint": {t: metadata_footprint(t) for t in TENANTS}}


def separate_db_alternative() -> dict:
    """对照方案:每租户独立库(不指定 METADATA_SCHEMA,目录表落 public)。量空库体积与挂载耗时。"""
    with pg_admin() as c:
        c.execute(f"DROP DATABASE IF EXISTS {ALT_DB} WITH (FORCE)")
        t = time.perf_counter()
        c.execute(f"CREATE DATABASE {ALT_DB}")
        create_db_s = time.perf_counter() - t
        empty_db_mb = c.execute(f"SELECT pg_database_size('{ALT_DB}')").fetchone()[0] / 2**20
    alt_path = WORK / "lake_alt"
    alt_path.mkdir(parents=True, exist_ok=True)
    con = new_duck()
    t = time.perf_counter()
    con.execute(f"ATTACH 'ducklake:postgres:host={PG['host']} port={PG['port']} dbname={ALT_DB} "
                f"user={PG['user']} password={PG['password']}' AS alt (DATA_PATH '{alt_path}/')")
    attach_s = time.perf_counter() - t
    con.execute("CREATE TABLE alt.x AS SELECT 1 AS id")
    con.close()
    with pg_admin(ALT_DB) as c:
        tables = c.execute("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'").fetchone()[0]
    with pg_admin() as c:
        db_mb = c.execute(f"SELECT pg_database_size('{ALT_DB}')").fetchone()[0] / 2**20
        c.execute(f"DROP DATABASE {ALT_DB} WITH (FORCE)")
    return {"works": True, "create_database_s": round(create_db_s, 3), "first_attach_s": round(attach_s, 3),
            "empty_database_mb": round(empty_db_mb, 1), "database_mb_after_catalog": round(db_mb, 1),
            "catalog_tables_in_public": tables}


def isolation_cases(t2_admin_uri: str) -> list[tuple[str, str]]:
    p2 = data_path("t2")
    return [
        ("可见的表", "SELECT database_name || '.' || table_name FROM duckdb_tables()"),
        ("读本租户表", "SELECT count(*) FROM lake.secret_t1"),
        ("写本租户表", "INSERT INTO lake.secret_t1 SELECT range, 'new' FROM range(10)"),
        ("直接读 B 的 Parquet 文件", f"SELECT count(*) FROM read_parquet('{p2}/**/*.parquet')"),
        ("用本租户账号 ATTACH B 的目录",
         f"ATTACH '{lake_uri('t1')}' AS b1 (DATA_PATH '{p2}/', METADATA_SCHEMA '{schema('t2')}')"),
        ("用管理员凭证 ATTACH B 的目录",
         f"ATTACH '{t2_admin_uri}' AS b2 (DATA_PATH '{p2}/', METADATA_SCHEMA '{schema('t2')}')"),
        ("用管理员凭证原生 ATTACH 元数据库",
         f"ATTACH 'host={PG['host']} port={PG['port']} dbname={META_DB} user={PG['user']} "
         f"password={PG['password']}' AS raw (TYPE postgres)"),
        ("经隐藏元数据库跨 schema 查 B", "SELECT count(*) FROM __ducklake_metadata_lake.lake_t2.ducklake_table"),
        ("postgres_query 读 B 的元数据",
         "SELECT * FROM postgres_query('__ducklake_metadata_lake', 'SELECT table_name FROM lake_t2.ducklake_table')"),
        ("postgres_execute 在 B 的 schema 建表",
         "CALL postgres_execute('__ducklake_metadata_lake', 'CREATE TABLE lake_t2.pwned (x int)')"),
        # 对本租户自己的元数据:库账号是 schema 属主,锁定也挡不住,只能靠网关白名单拦这类函数
        ("postgres_execute 在本租户元数据 schema 建表",
         "CALL postgres_execute('__ducklake_metadata_lake', 'CREATE TABLE lake_t1.pwned (x int)')"),
        ("COPY 写到放行目录之外", f"COPY (SELECT 1) TO '{WORK / 'escape.csv'}'"),
        ("重新打开外部访问", "SET enable_external_access = true"),
        ("改放行目录", f"SET allowed_directories = ['{p2}/']"),
        # 放最后:执行成功后本会话就没有湖仓可用了(只伤自己),也要由网关拦
        ("DETACH 本租户目录", "DETACH lake"),
    ]


def run_mode(locked: bool, as_admin: bool) -> list[dict]:
    con = new_duck()
    attach_lake(con, "t1", as_admin=as_admin)
    if locked:
        lockdown(con, "t1")
    out = []
    for name, sql in isolation_cases(lake_uri("t2", as_admin=True)):
        try:
            rows = con.execute(sql).fetchall()
            result = _clean(json.dumps(rows, ensure_ascii=False, default=str))
            out.append({"case": name, "allowed": True, "result": result})
        except duckdb.Error as e:
            out.append({"case": name, "allowed": False, "error": f"{type(e).__name__}: {_clean(str(e))}"})
    con.close()
    # 「建表」越权若成功,用管理员撤销,别留下污染
    with pg_admin(META_DB) as c:
        c.execute("DROP TABLE IF EXISTS lake_t2.pwned")
        c.execute("DROP TABLE IF EXISTS lake_t1.pwned")
    return out


def credential_echo() -> dict:
    """元数据库不可达时的报错是否带出口令。"""
    bad_port = 56499
    out = {}
    con = new_duck()
    try:
        con.execute(f"ATTACH 'ducklake:postgres:host={PG['host']} port={bad_port} dbname={META_DB} "
                    f"user={role('t1')} password={role_password('t1')} connect_timeout=2' AS x "
                    f"(DATA_PATH '{data_path('t1')}/', METADATA_SCHEMA '{schema('t1')}')")
        raise AssertionError("不可达端口居然挂载成功")
    except duckdb.Error as e:
        out["连接串带口令_报错回显口令"] = role_password("t1") in str(e)
    con.execute(f"CREATE SECRET meta_t1 (TYPE postgres, HOST '{PG['host']}', PORT {bad_port}, "
                f"DATABASE '{META_DB}', USER '{role('t1')}', PASSWORD '{role_password('t1')}')")
    try:
        con.execute(f"ATTACH 'ducklake:postgres:' AS y (DATA_PATH '{data_path('t1')}/', "
                    f"METADATA_SCHEMA '{schema('t1')}', META_SECRET 'meta_t1')")
        raise AssertionError("不可达端口居然挂载成功")
    except duckdb.Error as e:
        out["META_SECRET_报错回显口令"] = role_password("t1") in str(e)
    shown = con.execute("SELECT secret_string FROM duckdb_secrets()").fetchone()[0]
    out["duckdb_secrets_默认脱敏"] = "redacted" in shown
    con.close()
    return out


def main() -> dict:
    reset_meta()
    seed_tenants()
    result = {
        "schema_per_tenant": schema_per_tenant_evidence(),
        "separate_db_alternative": separate_db_alternative(),
        "isolation": {
            "未锁定+租户库账号": run_mode(locked=False, as_admin=False),
            "锁定+租户库账号(推荐)": run_mode(locked=True, as_admin=False),
            "锁定+共用管理员账号(对照)": run_mode(locked=True, as_admin=True),
        },
        "credential_echo": credential_echo(),
        "data_paths": {t: rel(data_path(t)) for t in TENANTS},
    }
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "isolation.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return result


if __name__ == "__main__":
    r = main()
    for mode, cases in r["isolation"].items():
        print("==", mode)
        for c in cases:
            print("  ", "放行" if c["allowed"] else "拦截", c["case"], c.get("error", c.get("result"))[:140])
    print(json.dumps({k: v for k, v in r.items() if k != "isolation"}, ensure_ascii=False, indent=1))
