"""把生成的 Parquet 装进各目标(17 §6.2「各档装载去处」)。

- 源库:PostgreSQL(asyncpg COPY)、MySQL(多行 INSERT)、SQL Server(pymssql 的 BCP 批量导入)。
  命名空间:PG 与 SQL Server 用模式 `mt_<档>[_t2]`,表名 `<层>__<表>`
  (如 `mt_eval.raw__scada_readings`);
  MySQL 测试账号只有一个库,表名加前缀 `mt_<档>[_t2]__<层>__<表>`。每次装载先删后建,可重复执行。
  源库风格表的表注释与列注释照词典写(没写注释的列就没有注释,《10》§5.1「无注释列」)。
- 样例主程序桩:产出 `stub/extend.json`(设备、工单、备件、供应商记录),给了 `stub_url` 就 POST 到
  `<stub_url>/_stub/load`(`replace: false`)。
- 湖仓(DuckLake):本包不装。离线环境没有 DuckLake 扩展,扩展由 P1-07 的扩展锁提供;
  在那之前 `--load lake` 明确报错,不假装成功。

连接串缺省取测试变量 `DF_TEST_SRC_PG16_URL`、`DF_TEST_SRC_MYSQL_URL`、`DF_TEST_SRC_MSSQL_URL`
(scripts/test-deps.sh 写出,17 §2.3)。
"""

# SQL 全由冻结词典与档参数拼成(不接外部输入),参数化不了表名与列名,故整文件放开 S608。
# ruff: noqa: S608

from __future__ import annotations

import asyncio
import json
import os
import urllib.request
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote, urlsplit

import duckdb

from tests.fixtures.maintenance.core import PROFILES, UTC_OFFSET_HOURS, load_dict
from tests.stubs.zens_stub import ids
from tests.stubs.zens_stub.seeds import MAINTENANCE_OBJECTS
from tests.stubs.zens_stub.state import iso, stable_id

ALLOWED = {
    "eval": {"pg", "mysql", "mssql", "lake", "stub"},
    "s10k": {"pg", "mysql", "mssql", "lake", "stub"},
    "s1m": {"pg", "mysql", "mssql", "lake"},
    "s10m": {"pg", "lake"},
}
# SQL Server 拉取路由有上限,s1m 只装 10 万行;s10m 的 PG 只给联邦用例取单侧 100 万行(17 §6.2)
ROW_LIMITS = {("s1m", "mssql"): 100_000, ("s10m", "pg"): 1_000_000}
DSN_ENV = {
    "pg": "DF_TEST_SRC_PG16_URL",
    "mysql": "DF_TEST_SRC_MYSQL_URL",
    "mssql": "DF_TEST_SRC_MSSQL_URL",
}
BATCH = 20_000
MY_CHUNK = 2_000
LOCAL_TZ = timezone(timedelta(hours=UTC_OFFSET_HOURS))


class LoadError(RuntimeError):
    pass


def namespace(profile: str, tenant: str) -> str:
    return f"mt_{profile}" + ("_t2" if tenant == "T2" else "")


def load_all(
    profile: str,
    out_dir: str,
    targets: list[str],
    tenant: str = "T1",
    stub_url: str | None = None,
    dsns: dict[str, str] | None = None,
) -> dict[str, Any]:
    bad = [t for t in targets if t not in ALLOWED[profile]]
    if bad:
        raise LoadError(f"{profile} 档不装 {', '.join(bad)}(17 §6.2 各档装载去处)")
    with open(os.path.join(out_dir, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    # Check only existing static prerequisites before any requested loader can write.
    configured_dsns: dict[str, str] = {}
    for target in targets:
        if target == "stub":
            continue
        if target == "lake":
            raise LoadError("湖仓装载需要 DuckLake 扩展,由 P1-07 的扩展锁提供;本环境未提供")
        dsn = (dsns or {}).get(target) or os.environ.get(DSN_ENV[target], "")
        if not dsn:
            raise LoadError(f"没有 {target} 连接串(变量 {DSN_ENV[target]})")
        configured_dsns[target] = dsn
    result: dict[str, Any] = {}
    for target in targets:
        if target == "stub":
            result["stub"] = load_stub(profile, out_dir, tenant, stub_url)
            continue
        limit = ROW_LIMITS.get((profile, target))
        tables = list(iter_tables(out_dir, manifest, limit))
        ns = namespace(profile, tenant)
        loader = {"pg": load_pg, "mysql": load_mysql, "mssql": load_mssql}[target]
        result[target] = loader(configured_dsns[target], ns, tables)
    return result


# ---------------------------------------------------------------- 读 Parquet


class Table:
    def __init__(self, public: str, path: str, limit: int | None, meta: dict[str, Any] | None):
        self.layer, self.name = public.split(".")
        self.path = path
        self.limit = limit
        con = duckdb.connect()
        self.columns = [
            (r[0], r[1]) for r in con.execute(f"DESCRIBE SELECT * FROM {self._src()}").fetchall()
        ]
        con.close()
        self.comment = (meta or {}).get("comment")
        self.col_comments = {c["name"]: c.get("comment") for c in (meta or {}).get("columns", [])}

    def _src(self) -> str:
        return "read_parquet('" + self.path.replace("'", "''") + "')"

    @property
    def local(self) -> str:
        return f"{self.layer}__{self.name}"

    def batches(self) -> Iterator[list[tuple[Any, ...]]]:
        con = duckdb.connect()
        con.execute("SET TimeZone = 'UTC'")
        sql = f"SELECT * FROM {self._src()}" + (f" LIMIT {self.limit}" if self.limit else "")
        cur = con.execute(sql)
        while True:
            rows = cur.fetchmany(BATCH)
            if not rows:
                break
            yield rows
        con.close()


def iter_tables(out_dir: str, manifest: dict[str, Any], limit: int | None) -> Iterator[Table]:
    src_meta = {t["name"]: t for t in manifest.get("source_tables", [])}
    for public, info in manifest["tables"].items():
        meta = src_meta.get(public.split(".")[1]) if public.startswith("src.") else None
        yield Table(public, os.path.join(out_dir, info["file"]), limit, meta)


def _naive_utc(
    rows: list[tuple[Any, ...]], tz_cols: list[int], date_cols: tuple[int, ...] = ()
) -> list[tuple[Any, ...]]:
    """带时区的时间戳换成 UTC 的无时区值(MySQL、SQL Server 列不带时区,17 §6.2 统一存 UTC);
    `date_cols` 里的日期换成当天零点(pymssql 的批量导入只收 datetime)。"""
    if not tz_cols and not date_cols:
        return rows
    out = []
    for row in rows:
        vals = list(row)
        for k in tz_cols:
            if isinstance(vals[k], datetime):
                vals[k] = vals[k].astimezone(UTC).replace(tzinfo=None)
        for k in date_cols:
            if isinstance(vals[k], date):
                vals[k] = datetime(vals[k].year, vals[k].month, vals[k].day)
        out.append(tuple(vals))
    return out


# ---------------------------------------------------------------- PostgreSQL


PG_TYPES = {
    "VARCHAR": "text",
    "INTEGER": "integer",
    "BIGINT": "bigint",
    "DOUBLE": "double precision",
    "BOOLEAN": "boolean",
    "DATE": "date",
    "TIMESTAMP": "timestamp",
    "TIMESTAMP WITH TIME ZONE": "timestamptz",
}


def _pg_type(duck: str) -> str:
    return duck.lower() if duck.startswith("DECIMAL") else PG_TYPES[duck]


def load_pg(dsn: str, ns: str, tables: list[Table]) -> dict[str, int]:
    return asyncio.run(_load_pg(dsn, ns, tables))


async def _load_pg(dsn: str, ns: str, tables: list[Table]) -> dict[str, int]:
    import asyncpg

    conn = await asyncpg.connect(dsn, timeout=30)
    counts: dict[str, int] = {}
    try:
        await conn.execute(f'DROP SCHEMA IF EXISTS "{ns}" CASCADE; CREATE SCHEMA "{ns}"')
        for t in tables:
            cols = ", ".join(f'"{c}" {_pg_type(ty)}' for c, ty in t.columns)
            await conn.execute(f'CREATE TABLE "{ns}"."{t.local}" ({cols})')
            if t.comment:
                await conn.execute(f'COMMENT ON TABLE "{ns}"."{t.local}" IS {_q(t.comment)}')
            for c, text in t.col_comments.items():
                if text:
                    await conn.execute(f'COMMENT ON COLUMN "{ns}"."{t.local}"."{c}" IS {_q(text)}')
            n = 0
            for rows in t.batches():
                await conn.copy_records_to_table(t.local, records=rows, schema_name=ns)
                n += len(rows)
            counts[t.local] = n
    finally:
        await conn.close()
    return counts


def _q(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


# ---------------------------------------------------------------- MySQL


MY_TYPES = {
    "VARCHAR": "VARCHAR(255)",
    "INTEGER": "INT",
    "BIGINT": "BIGINT",
    "DOUBLE": "DOUBLE",
    "BOOLEAN": "TINYINT(1)",
    "DATE": "DATE",
    "TIMESTAMP": "DATETIME(6)",
    "TIMESTAMP WITH TIME ZONE": "DATETIME(6)",
}


def _parts(dsn: str) -> tuple[str, int, str, str, str]:
    u = urlsplit(dsn)
    return (
        u.hostname or "127.0.0.1",
        int(u.port or 0),
        unquote(u.username or ""),
        unquote(u.password or ""),
        u.path.lstrip("/"),
    )


def load_mysql(dsn: str, ns: str, tables: list[Table]) -> dict[str, int]:
    import pymysql

    host, port, user, password, db = _parts(dsn)
    conn = pymysql.connect(
        host=host,
        port=port or 3306,
        user=user,
        password=password,
        database=db,
        charset="utf8mb4",
        autocommit=False,
    )
    counts: dict[str, int] = {}
    try:
        with conn.cursor() as cur:
            for t in tables:
                name = f"{ns}__{t.local}"
                cols = []
                for c, ty in t.columns:
                    my = ty if ty.startswith("DECIMAL") else MY_TYPES[ty]
                    note = t.col_comments.get(c)
                    cols.append(f"`{c}` {my}" + (f" COMMENT {_q(note)}" if note else ""))
                table_note = f" COMMENT={_q(t.comment)}" if t.comment else ""
                cur.execute(f"DROP TABLE IF EXISTS `{name}`")
                cur.execute(
                    f"CREATE TABLE `{name}` ({', '.join(cols)}) DEFAULT CHARSET=utf8mb4"
                    + table_note
                )
                tz = [k for k, (_, ty) in enumerate(t.columns) if ty == "TIMESTAMP WITH TIME ZONE"]
                marks = ", ".join(["%s"] * len(t.columns))
                n = 0
                for rows in t.batches():
                    fixed = _naive_utc(rows, tz)
                    # pymysql 把一批拼成一条多行 INSERT;按 MY_CHUNK 切,免得超过 max_allowed_packet
                    for k in range(0, len(fixed), MY_CHUNK):
                        cur.executemany(
                            f"INSERT INTO `{name}` VALUES ({marks})", fixed[k : k + MY_CHUNK]
                        )
                        conn.commit()  # 小事务:测试容器数据目录在 tmpfs 上且限内存
                    n += len(rows)
                conn.commit()
                counts[name] = n
    finally:
        conn.close()
    return counts


# ---------------------------------------------------------------- SQL Server


MS_TYPES = {
    "VARCHAR": "NVARCHAR(255)",
    "INTEGER": "INT",
    "BIGINT": "BIGINT",
    "DOUBLE": "FLOAT",
    "BOOLEAN": "BIT",
    "DATE": "DATE",
    "TIMESTAMP": "DATETIME2(6)",
    "TIMESTAMP WITH TIME ZONE": "DATETIME2(6)",
}


def load_mssql(dsn: str, ns: str, tables: list[Table]) -> dict[str, int]:
    import pymssql

    host, port, user, password, db = _parts(dsn)
    conn = pymssql.connect(
        server=host,
        port=str(port or 1433),
        user=user,
        password=password,
        database=db or "master",
        autocommit=True,
    )
    counts: dict[str, int] = {}
    try:
        cur = conn.cursor()
        cur.execute(f"IF SCHEMA_ID('{ns}') IS NULL EXEC('CREATE SCHEMA [{ns}]')")
        for t in tables:
            full = f"[{ns}].[{t.local}]"
            cols = ", ".join(
                f"[{c}] {ty if ty.startswith('DECIMAL') else MS_TYPES[ty]}" for c, ty in t.columns
            )
            cur.execute(f"IF OBJECT_ID('{ns}.{t.local}') IS NOT NULL DROP TABLE {full}")
            cur.execute(f"CREATE TABLE {full} ({cols})")
            _ms_comments(cur, ns, t)
            dates = tuple(k for k, (_, ty) in enumerate(t.columns) if ty == "DATE")
            tz = [k for k, (_, ty) in enumerate(t.columns) if ty == "TIMESTAMP WITH TIME ZONE"]
            n = 0
            for rows in t.batches():
                fixed = _naive_utc(rows, tz, dates)
                conn.bulk_copy(f"{ns}.{t.local}", fixed, batch_size=BATCH)
                n += len(rows)
            counts[f"{ns}.{t.local}"] = n
    finally:
        conn.close()
    return counts


def _ms_comments(cur: Any, ns: str, t: Table) -> None:
    def prop(text: str, level2: str | None) -> str:
        tail = f", N'COLUMN', N'{level2}'" if level2 else ""
        return (
            f"EXEC sp_addextendedproperty N'MS_Description', N{_q(text)}, N'SCHEMA', N'{ns}', "
            f"N'TABLE', N'{t.local}'{tail}"
        )

    if t.comment:
        cur.execute(prop(t.comment, None))
    for c, text in t.col_comments.items():
        if text:
            cur.execute(prop(text, c))


# ---------------------------------------------------------------- 样例主程序桩


def stub_block(profile: str, out_dir: str, tenant: str) -> dict[str, Any]:
    """主程序侧记录的装载块(17 §6.1:eval 设备 120 + 工单约 18000;其余档 1 万条)。"""
    i = ids()
    tid = i[tenant]
    owner = i["A"] if tenant == "T1" else i["T2_U"]
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")

    def rows(rel: str, sql: str) -> list[dict[str, Any]]:
        path = os.path.join(out_dir, rel).replace("'", "''")
        cur = con.execute(sql.replace("{src}", f"read_parquet('{path}')"))
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

    equipment = rows("dwd/equipment.parquet", "SELECT * FROM {src} ORDER BY equipment_code")
    eq_id = {
        e["equipment_code"]: stable_id(tenant, "equipment", e["equipment_code"]) for e in equipment
    }
    limit = PROFILES[profile].stub_work_orders
    orders = rows(
        "dwd/work_order.parquet",
        "SELECT * FROM (SELECT DISTINCT ON (order_id) * FROM {src} ORDER BY order_id) "
        f"ORDER BY order_id LIMIT {limit}",
    )
    parts = rows(
        "dwd/spare_part_usage.parquet",
        "SELECT DISTINCT part_no, part_category FROM {src} ORDER BY part_no",
    )
    con.close()
    suppliers = load_dict("parts")["suppliers"]
    records = {
        "equipment": [
            _record(
                eq_id[e["equipment_code"]],
                owner,
                f"{e['commissioned_on']}T00:00:00Z",
                {
                    "code": e["equipment_code"],
                    "name": e["equipment_name"],
                    "line": e["line"],
                    "category": e["category"],
                    "status_text": "在用",
                    "department_code": e["workshop"],
                },
            )
            for e in equipment
        ],
        "work_order": [_work_order(tenant, owner, o, eq_id) for o in orders],
        "spare_part": [
            _record(
                stable_id(tenant, "spare_part", p["part_no"]),
                owner,
                "2025-01-01T00:00:00Z",
                {"part_no": p["part_no"], "name": p["part_no"], "category": p["part_category"]},
            )
            for p in parts
        ],
        "supplier": [
            _record(
                stable_id(tenant, "supplier", s["code"]),
                owner,
                "2025-01-01T00:00:00Z",
                {"supplier_code": s["code"], "name": s["name"], "city": s["city"]},
            )
            for s in suppliers
        ],
    }
    objects = {
        **MAINTENANCE_OBJECTS,
        "work_order": {
            "properties": [
                "title",
                "status",
                "dept_id",
                "order_no",
                "equipment_code",
                "order_type",
                "reported_at",
                "technician",
            ],
            "title_property": "title",
            "identity": ["order_no"],
            "unique": ["order_no"],
            "links": {"work_order_equipment": {"target": "equipment"}},
        },
    }
    return {"extend": [{"tenant_id": tid, "objects": objects, "records": records}]}


def _record(rid: str, owner: str, at: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"id": rid, "data": data, "created_by": owner, "created_at": at}


def _work_order(
    tenant: str, owner: str, o: dict[str, Any], eq_id: dict[str, str]
) -> dict[str, Any]:
    # 生成数据的 reported_at 是业务本地时间(Asia/Shanghai,UTC+8,core.UTC_OFFSET_HOURS)
    reported = o["reported_at"].replace(tzinfo=LOCAL_TZ)
    data = {
        "title": f"{o['equipment_code'] or '未知设备'} {o['fault_type'] or o['order_type']}",
        "status": o["status"],
        "order_no": o["order_id"],
        "equipment_code": o["equipment_code"],
        "order_type": o["order_type"],
        "reported_at": reported.isoformat(),
        "technician": o["technician"],
    }
    rec = _record(
        stable_id(tenant, "work_order", o["order_id"]), owner, iso(reported.astimezone(UTC)), data
    )
    target = eq_id.get(o["equipment_code"] or "")
    if target:
        rec["links"] = {"work_order_equipment": target}
    return rec


def load_stub(profile: str, out_dir: str, tenant: str, stub_url: str | None) -> dict[str, Any]:
    block = stub_block(profile, out_dir, tenant)
    os.makedirs(os.path.join(out_dir, "stub"), exist_ok=True)
    path = os.path.join(out_dir, "stub", f"extend-{tenant.lower()}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(block, fh, ensure_ascii=False)
    counts = {k: len(v) for k, v in block["extend"][0]["records"].items()}
    if stub_url:
        if urlsplit(stub_url).hostname != "127.0.0.1":
            raise LoadError("桩控制接口只在本机回环上(17 §5.1)")
        body = json.dumps({"replace": False, **block}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310 - 上面已限本机回环
            stub_url.rstrip("/") + "/_stub/load",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - 上面已限本机回环
            if resp.status != 200:
                raise LoadError(f"桩装载失败:HTTP {resp.status}")
    return {"file": os.path.relpath(path, out_dir), "records": counts}
