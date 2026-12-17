"""数据生成器的装载去处(17 §6.2):eval、s10k 装进 PG16、MySQL 8.4、SQL Server 2022 与样例主程序桩。

用测试依赖容器(scripts/test-deps.sh);每个库核对:表数与各表行数等于清单、金额合计与读数最晚时间
与 Parquet 一致(时间戳统一存 UTC)、词典里的列注释落库而「无注释列」确实没有注释、重复装载幂等、
T2 落在独立的命名空间。桩装载走真 HTTP 控制接口(只连 127.0.0.1)。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest

from tests.fixtures.maintenance import generate as gen
from tests.fixtures.maintenance import loaders
from tests.fixtures.maintenance.core import PROFILES
from tests.stubs.zens_stub import StubConfig, ZensStub, default_seed, ids
from tests.stubs.zens_stub.server import serve
from tests.support.clock import SystemClock

pytestmark = pytest.mark.live

DSN_NAME = {"pg": "pg16", "mysql": "mysql", "mssql": "mssql"}


@pytest.fixture(scope="module")
def data(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    out = {}
    for profile in ("eval", "s10k"):
        out[profile] = tmp_path_factory.mktemp(profile)
        gen.generate(profile, gen.DEFAULT_SEED, str(out[profile]))
    out["eval_t2"] = tmp_path_factory.mktemp("eval_t2")
    gen.generate("eval", gen.DEFAULT_SEED + 1, str(out["eval_t2"]), "T2")
    return out


def _parquet_facts(out: Path) -> dict[str, Any]:
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    amount = con.execute(
        "SELECT sum(amount) FROM read_parquet(?)", [str(out / "dwd" / "spare_part_usage.parquet")]
    ).fetchone()
    latest = con.execute(
        "SELECT max(read_at) FROM read_parquet(?)", [str(out / "raw" / "scada_readings.parquet")]
    ).fetchone()
    assert amount is not None and latest is not None
    return {"amount": Decimal(amount[0]), "latest": latest[0].astimezone(UTC).replace(tzinfo=None)}


def _manifest(out: Path) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    return doc


# ---------------------------------------------------------------- 各库的查询


def _one(cur: Any) -> Any:
    row = cur.fetchone()
    assert row is not None
    return row[0]


def _pg(dsn: str, ns: str) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        import asyncpg

        conn = await asyncpg.connect(dsn, timeout=30)
        try:
            counts = {}
            for row in await conn.fetch(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = $1", ns
            ):
                name = row["table_name"]
                counts[name] = await conn.fetchval(f'SELECT count(*) FROM "{ns}"."{name}"')  # noqa: S608
            amount = await conn.fetchval(f'SELECT sum(amount) FROM "{ns}".dwd__spare_part_usage')  # noqa: S608
            latest = await conn.fetchval(f'SELECT max(read_at) FROM "{ns}".raw__scada_readings')  # noqa: S608
            comments = {
                r["attname"]: r["c"]
                for r in await conn.fetch(
                    "SELECT a.attname, col_description(a.attrelid, a.attnum) AS c "
                    "FROM pg_attribute a WHERE a.attrelid = to_regclass($1) AND a.attnum > 0",
                    f'"{ns}".src__sbtz',
                )
            }
            table_comment = await conn.fetchval(
                "SELECT obj_description(to_regclass($1), 'pg_class')", f'"{ns}".src__sbtz'
            )
        finally:
            await conn.close()
        return {
            "counts": counts,
            "amount": amount,
            "latest": latest.astimezone(UTC).replace(tzinfo=None),
            "comments": comments,
            "table_comment": table_comment,
        }

    return asyncio.run(run())


def _mysql(dsn: str, ns: str) -> dict[str, Any]:
    import pymysql

    host, port, user, password, db = loaders._parts(dsn)
    conn = pymysql.connect(host=host, port=port, user=user, password=password, database=db)
    prefix = f"{ns}__"
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name, table_comment FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name LIKE %s",
                [prefix.replace("_", "\\_") + "%"],
            )
            rows = cur.fetchall()
            counts, table_comment = {}, None
            for name, note in rows:
                cur.execute(f"SELECT count(*) FROM `{name}`")  # noqa: S608
                counts[name[len(prefix) :]] = cur.fetchone()[0]
                if name == prefix + "src__sbtz":
                    table_comment = note
            cur.execute(f"SELECT sum(amount) FROM `{prefix}dwd__spare_part_usage`")  # noqa: S608
            amount = cur.fetchone()[0]
            cur.execute(f"SELECT max(read_at) FROM `{prefix}raw__scada_readings`")  # noqa: S608
            latest = cur.fetchone()[0]
            cur.execute(
                "SELECT column_name, column_comment FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = %s",
                [prefix + "src__sbtz"],
            )
            comments = {c: (n or None) for c, n in cur.fetchall()}
    finally:
        conn.close()
    return {
        "counts": counts,
        "amount": amount,
        "latest": latest,
        "comments": comments,
        "table_comment": table_comment,
    }


def _mssql(dsn: str, ns: str) -> dict[str, Any]:
    import pymssql

    host, port, user, password, db = loaders._parts(dsn)
    conn = pymssql.connect(
        server=host, port=str(port), user=user, password=password, database=db or "master"
    )
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT t.name FROM sys.tables t JOIN sys.schemas s ON s.schema_id = t.schema_id "
            "WHERE s.name = %s",
            (ns,),
        )
        counts = {}
        for name in [str(r[0]) for r in cur.fetchall()]:
            cur.execute(f"SELECT count(*) FROM [{ns}].[{name}]")  # noqa: S608
            counts[name] = _one(cur)
        cur.execute(f"SELECT sum(amount) FROM [{ns}].[dwd__spare_part_usage]")  # noqa: S608
        amount = _one(cur)
        cur.execute(f"SELECT max(read_at) FROM [{ns}].[raw__scada_readings]")  # noqa: S608
        latest = _one(cur)
        cur.execute(
            "SELECT objname, CAST(value AS NVARCHAR(400)) FROM fn_listextendedproperty("
            "'MS_Description', 'SCHEMA', %s, 'TABLE', 'src__sbtz', 'COLUMN', default)",
            (ns,),
        )
        comments = {str(c): str(v) for c, v in cur.fetchall()}
        cur.execute(
            "SELECT CAST(value AS NVARCHAR(400)) FROM fn_listextendedproperty("
            "'MS_Description', 'SCHEMA', %s, 'TABLE', 'src__sbtz', default, default)",
            (ns,),
        )
        row = cur.fetchone()
    finally:
        conn.close()
    return {
        "counts": counts,
        "amount": amount,
        "latest": latest,
        "comments": comments,
        "table_comment": row[0] if row else None,
    }


QUERY: dict[str, Callable[[str, str], dict[str, Any]]] = {
    "pg": _pg,
    "mysql": _mysql,
    "mssql": _mssql,
}


# ---------------------------------------------------------------- 用例


@pytest.mark.parametrize("target", ["pg", "mysql", "mssql"])
@pytest.mark.parametrize("profile", ["eval", "s10k"])
def test_load_into_source_db(
    target: str, profile: str, data: dict[str, Path], live_dsn: Callable[[str], str]
) -> None:
    dsn = live_dsn(DSN_NAME[target])
    out = data[profile]
    manifest = _manifest(out)
    for _ in range(2):  # 第二遍验证「先删后建」可重复执行
        loaders.load_all(profile, str(out), [target], dsns={target: dsn})
    got = QUERY[target](dsn, loaders.namespace(profile, "T1"))
    want = {p.replace(".", "__"): t["rows"] for p, t in manifest["tables"].items()}
    assert got["counts"] == want
    if profile == "eval":
        facts = _parquet_facts(out)
        assert Decimal(got["amount"]) == facts["amount"]
        assert got["latest"] == facts["latest"]
        assert got["table_comment"] == "设备台账"
        assert got["comments"].get("sbbm") == "设备编码"
        assert not got["comments"].get("cj")  # 词典里的「无注释列」(《10》§5.1)


@pytest.mark.parametrize("target", ["pg", "mysql", "mssql"])
def test_tenant_t2_has_own_namespace(
    target: str, data: dict[str, Path], live_dsn: Callable[[str], str]
) -> None:
    dsn = live_dsn(DSN_NAME[target])
    loaders.load_all("eval", str(data["eval_t2"]), [target], tenant="T2", dsns={target: dsn})
    t2 = QUERY[target](dsn, "mt_eval_t2")
    assert (
        t2["counts"]["dwd__work_order"]
        == _manifest(data["eval_t2"])["tables"]["dwd.work_order"]["rows"]
    )
    assert Decimal(t2["amount"]) == _parquet_facts(data["eval_t2"])["amount"]
    assert Decimal(t2["amount"]) != _parquet_facts(data["eval"])["amount"]


@pytest.mark.parametrize("profile", ["eval", "s10k"])
def test_load_into_stub_over_http(profile: str, data: dict[str, Path]) -> None:
    stub = ZensStub(SystemClock(), StubConfig())
    stub.load(default_seed())
    srv = serve(stub)
    try:
        result = loaders.load_all(profile, str(data[profile]), ["stub"], stub_url=srv.control_url)
    finally:
        srv.close()
    tenant = stub.tenants[ids()["T1"]]
    counts = result["stub"]["records"]
    assert len(tenant.records["equipment"]) == counts["equipment"] == PROFILES[profile].equipment
    assert len(tenant.records["work_order"]) == counts["work_order"] + 3  # 加缺省种子的 R1–R3
    assert counts["work_order"] == PROFILES[profile].stub_work_orders
    linked = [r for r in tenant.records["work_order"].values() if r.links]
    assert linked and all(
        r.links["work_order_equipment"] in tenant.records["equipment"] for r in linked
    )
