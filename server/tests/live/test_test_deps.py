"""依赖容器冒烟(17 §2.3):每个容器真连一次,确认 L2 集成用例的地基可用。

这些用例只证明「容器起来了、驱动能连上、版本是锁定的那个」;各模块的真实集成用例由各自的包补。
连接串来自 scripts/test-deps.sh 写出的 DF_TEST_*_URL;闸门模式下缺变量即失败(17-02)。
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import unquote, urlsplit

import asyncpg
import pymssql
import pymysql
import pytest

pytestmark = [pytest.mark.live, pytest.mark.req("17:17-02")]


def _parts(url: str) -> tuple[str, int, str, str, str]:
    parsed = urlsplit(url)
    assert parsed.hostname == "127.0.0.1", "依赖容器端口只绑本机回环(17 §2.3)"
    assert parsed.port is not None
    return (
        parsed.hostname,
        parsed.port,
        unquote(parsed.username or ""),
        unquote(parsed.password or ""),
        parsed.path.lstrip("/"),
    )


async def _pg_version(url: str) -> tuple[int, bool]:
    conn = await asyncpg.connect(url, timeout=10)
    try:
        version = await conn.fetchval("SHOW server_version_num")
        has_vector = await conn.fetchval(
            "SELECT count(*) > 0 FROM pg_available_extensions WHERE name = 'vector'"
        )
        return int(version) // 10000, bool(has_vector)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_meta_pg_is_pg16_with_pgvector(live_dsn: Callable[[str], str]) -> None:
    major, has_vector = await _pg_version(live_dsn("meta"))
    assert major == 16
    assert has_vector, "元数据库镜像必须带 pgvector(02 §3.1)"


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "major"), [("pg16", 16), ("pg12", 12)])
async def test_source_postgres_versions(
    live_dsn: Callable[[str], str], name: str, major: int
) -> None:
    got, _ = await _pg_version(live_dsn(name))
    assert got == major


def test_source_mysql_84(live_dsn: Callable[[str], str]) -> None:
    host, port, user, password, database = _parts(live_dsn("mysql"))
    conn = pymysql.connect(
        host=host, port=port, user=user, password=password, database=database, connect_timeout=10
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT VERSION()")
            row = cursor.fetchone()
        assert row is not None
        assert str(row[0]).startswith("8.4.")
    finally:
        conn.close()


def test_source_mssql_2022(live_dsn: Callable[[str], str]) -> None:
    host, port, user, password, database = _parts(live_dsn("mssql"))
    conn = pymssql.connect(
        server=host,
        port=str(port),
        user=user,
        password=password,
        database=database,
        login_timeout=10,
    )
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT CAST(SERVERPROPERTY('ProductMajorVersion') AS int)")
        row = cursor.fetchone()
        assert row is not None
        assert row[0] == 16, "SQL Server 2022 的主版本号是 16"
    finally:
        conn.close()
