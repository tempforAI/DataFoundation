from __future__ import annotations

import ipaddress
import secrets
from collections.abc import Callable
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest

from datafoundation.actions.sql import TableShape, parse_action
from datafoundation.config import Secret
from datafoundation.connect import action_postgres
from datafoundation.connect.action_postgres import execute_postgres_action
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.source import PostgresConfig
from tests.support.metadb import run


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("06:C-32")
@pytest.mark.req("06:C-33")
def test_actual_synthetic_pg_action_rollback_and_commit(
    live_dsn: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    dsn = live_dsn("pg16")
    u = urlsplit(dsn)
    assert u.hostname == "127.0.0.1" and u.port
    source_port = u.port
    database = "action_fixture_" + uuid4().hex
    username = "action_writer_" + uuid4().hex
    password = secrets.token_hex(24)

    async def body() -> None:
        admin = await asyncpg.connect(dsn)
        try:
            await admin.execute(f"CREATE ROLE {username} LOGIN PASSWORD '{password}'")  # noqa:S608
            await admin.execute(f"CREATE DATABASE {database}")  # noqa:S608
            db = await asyncpg.connect(dsn, database=database)
            try:
                await db.execute(
                    "CREATE SCHEMA sales; CREATE TABLE sales.orders"
                    "(id integer PRIMARY KEY,status text)"
                )
                await db.execute("INSERT INTO sales.orders VALUES(1,'old'),(2,'old')")
                await db.execute(f"GRANT USAGE ON SCHEMA sales TO {username}")  # noqa:S608
                await db.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON sales.orders TO {username}")  # noqa:S608
                cfg = PostgresConfig(
                    host="127.0.0.1",
                    port=source_port,
                    database=database,
                    username=username,
                    sslmode="disable",
                )
                policy = EgressPolicy("single")
                shape = TableShape("sales", "orders", frozenset({"id", "status"}), ("id",))
                schemas = {"properties": {"id": {"type": "integer"}, "status": {"type": "string"}}}
                plan = parse_action(
                    "UPDATE sales.orders SET status=:status WHERE id=:id",
                    "postgresql",
                    "sales.orders",
                    shape,
                    schemas,
                )
                # Production policy must reject actual localhost before any action.
                blocked = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    plan,
                    {"id": 1, "status": "new"},
                    preview=True,
                    expected=None,
                    max_rows=1,
                )
                assert blocked.status == "failed"

                async def fixture_pin(p: EgressPolicy, host: str, port: int) -> PinnedTarget:
                    assert host == "127.0.0.1" and port == source_port
                    return PinnedTarget(host, ipaddress.ip_address(host), port)

                monkeypatch.setattr(action_postgres, "pin_target", fixture_pin)
                preview = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    plan,
                    {"id": 1, "status": "new"},
                    preview=True,
                    expected=None,
                    max_rows=1,
                )
                assert preview.status == "succeeded" and preview.affected == 1
                assert preview.preview_rows == (
                    {"id": 1, "status": {"before": "old", "after": "new"}},
                )
                assert await db.fetchval("SELECT status FROM sales.orders WHERE id=1") == "old"
                stale = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    plan,
                    {"id": 1, "status": "new"},
                    preview=False,
                    expected=2,
                    max_rows=2,
                )
                assert stale.code == "action_preview_stale"
                assert await db.fetchval("SELECT status FROM sales.orders WHERE id=1") == "old"
                exact = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    plan,
                    {"id": 1, "status": "new"},
                    preview=False,
                    expected=1,
                    max_rows=1,
                )
                assert exact.status == "succeeded"
                assert await db.fetchval("SELECT status FROM sales.orders WHERE id=1") == "new"
                await db.execute("""CREATE FUNCTION sales.no_effect() RETURNS trigger
                    LANGUAGE plpgsql AS
                    $$BEGIN RETURN NEW; END$$; CREATE TRIGGER guard BEFORE UPDATE ON sales.orders
                    FOR EACH ROW EXECUTE FUNCTION sales.no_effect()""")
                triggers = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    plan,
                    {"id": 1, "status": "another"},
                    preview=True,
                    expected=None,
                    max_rows=1,
                )
                assert triggers.code == "action_sql_forbidden"
                assert await db.fetchval("SELECT status FROM sales.orders WHERE id=1") == "new"
            finally:
                await db.close()
        finally:
            await admin.execute(f"DROP DATABASE IF EXISTS {database}")  # noqa:S608
            await admin.execute(f"DROP ROLE IF EXISTS {username}")  # noqa:S608
            await admin.close()

    run(body())
