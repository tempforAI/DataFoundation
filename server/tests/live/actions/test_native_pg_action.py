from __future__ import annotations

import asyncio
import ipaddress
import secrets
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest

from datafoundation.actions.sql import Plan, TableShape, parse_action
from datafoundation.config import Secret
from datafoundation.connect import action_postgres
from datafoundation.connect.action_postgres import execute_postgres_action
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.native_identity import (
    BoundIdentity,
    RelationIdentity,
    read_database_identity,
)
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
                db_identity = await read_database_identity(db)
                oid = await db.fetchval("SELECT 'sales.orders'::regclass::oid::bigint")
                identity = RelationIdentity.parse(db_identity, oid)
                assert identity is not None
                expected_identity = identity.bind(1)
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
                    expected_identity=expected_identity,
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
                    expected_identity=expected_identity,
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
                    expected_identity=expected_identity,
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
                    expected_identity=expected_identity,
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
                    expected_identity=expected_identity,
                )
                assert triggers.code == "action_sql_forbidden"
                assert await db.fetchval("SELECT status FROM sales.orders WHERE id=1") == "new"
                await db.execute("DROP TRIGGER guard ON sales.orders")
                await db.execute(
                    "CREATE TABLE sales.child(id integer PRIMARY KEY,status text);"
                    "INSERT INTO sales.child VALUES(1,'child')"
                )
                await db.execute(f"GRANT SELECT,UPDATE ON sales.child TO {username}")  # noqa:S608
                original_check = action_postgres._check_shape
                locked, release = asyncio.Event(), asyncio.Event()
                entered = asyncio.Event()

                async def after_lock(
                    conn: Any, checked_plan: Plan, identity: BoundIdentity
                ) -> None:
                    locked.set()
                    await release.wait()
                    await original_check(conn, checked_plan, identity)

                ddl = await asyncpg.connect(dsn, database=database)
                try:
                    monkeypatch.setattr(action_postgres, "_check_shape", after_lock)
                    native_task = asyncio.create_task(
                        execute_postgres_action(
                            cfg,
                            Secret(password),
                            policy,
                            plan,
                            {"id": 1, "status": "committed"},
                            preview=False,
                            expected=1,
                            max_rows=1,
                            expected_identity=expected_identity,
                        )
                    )

                    async def attach_child() -> None:
                        entered.set()
                        await ddl.execute("ALTER TABLE sales.child INHERIT sales.orders")

                    ddl_task = None
                    try:
                        await asyncio.wait_for(locked.wait(), 3)
                        ddl_task = asyncio.create_task(attach_child())
                        await asyncio.wait_for(entered.wait(), 3)
                        pid = ddl.get_server_pid()
                        async with asyncio.timeout(3):
                            while not await db.fetchval(
                                "SELECT cardinality(pg_blocking_pids($1))>0", pid
                            ):
                                await asyncio.sleep(0.01)
                        assert not ddl_task.done()
                        # Only now allow the real checked action to complete; DDL
                        # must not add the child between shape check and actual DML.
                        release.set()
                        done = await native_task
                        assert done.status == "succeeded" and done.affected == 1
                        await ddl_task
                    finally:
                        release.set()
                        if not native_task.done():
                            native_task.cancel()
                        if ddl_task is not None and not ddl_task.done():
                            ddl_task.cancel()
                        await asyncio.gather(
                            native_task, *([ddl_task] if ddl_task else []), return_exceptions=True
                        )
                        monkeypatch.setattr(action_postgres, "_check_shape", original_check)
                finally:
                    await ddl.close()

                assert (
                    await db.fetchval("SELECT status FROM ONLY sales.orders WHERE id=1")
                    == "committed"
                )
                assert await db.fetchval("SELECT status FROM sales.child WHERE id=1") == "child"
                parent_result = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    plan,
                    {"id": 1, "status": "must_not_write"},
                    preview=False,
                    expected=1,
                    max_rows=1,
                    expected_identity=expected_identity,
                )
                assert parent_result.code == "action_sql_forbidden"
                child_shape = TableShape("sales", "child", frozenset({"id", "status"}), ("id",))
                child_plan = parse_action(
                    "UPDATE sales.child SET status=:status WHERE id=:id",
                    "postgresql",
                    "sales.child",
                    child_shape,
                    schemas,
                )
                child_identity = RelationIdentity.parse(
                    await read_database_identity(db),
                    await db.fetchval("SELECT 'sales.child'::regclass::oid::bigint"),
                )
                assert child_identity is not None
                child_result = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    child_plan,
                    {"id": 1, "status": "must_not_write"},
                    preview=False,
                    expected=1,
                    max_rows=1,
                    expected_identity=child_identity.bind(1),
                )
                assert child_result.code == "action_sql_forbidden"
                assert (
                    await db.fetchval("SELECT status FROM ONLY sales.orders WHERE id=1")
                    == "committed"
                )
                assert await db.fetchval("SELECT status FROM sales.child WHERE id=1") == "child"
                # Remove inheritance so the next failures isolate real rewrite
                # and cascading-FK semantics rather than an earlier guard.
                await db.execute("ALTER TABLE sales.child NO INHERIT sales.orders")
                await db.execute(
                    "CREATE RULE side_write AS ON UPDATE TO sales.orders "
                    "DO ALSO UPDATE sales.child SET status='rule' WHERE id=OLD.id"
                )
                for preview_mode in (True, False):
                    result = await execute_postgres_action(
                        cfg,
                        Secret(password),
                        policy,
                        plan,
                        {"id": 1, "status": "blocked"},
                        preview=preview_mode,
                        expected=None if preview_mode else 1,
                        max_rows=1,
                        expected_identity=expected_identity,
                    )
                    assert result.code == "action_sql_forbidden"
                    assert (
                        await db.fetchval("SELECT status FROM sales.orders WHERE id=1")
                        == "committed"
                    )
                    assert await db.fetchval("SELECT status FROM sales.child WHERE id=1") == "child"
                await db.execute("DROP RULE side_write ON sales.orders")
                await db.execute(
                    "ALTER TABLE sales.child ADD CONSTRAINT cascade_fk FOREIGN KEY(id) "
                    "REFERENCES sales.orders(id) ON DELETE CASCADE"
                )
                delete_plan = parse_action(
                    "DELETE FROM sales.orders WHERE id=:id",
                    "postgresql",
                    "sales.orders",
                    shape,
                    schemas,
                )
                for preview_mode in (True, False):
                    result = await execute_postgres_action(
                        cfg,
                        Secret(password),
                        policy,
                        delete_plan,
                        {"id": 1, "status": "unused"},
                        preview=preview_mode,
                        expected=None if preview_mode else 1,
                        max_rows=1,
                        expected_identity=expected_identity,
                    )
                    assert result.code == "action_sql_forbidden"
                    assert (
                        await db.fetchval("SELECT status FROM sales.orders WHERE id=1")
                        == "committed"
                    )
                    assert await db.fetchval("SELECT status FROM sales.child WHERE id=1") == "child"
                await db.execute(
                    "ALTER TABLE sales.child DROP CONSTRAINT cascade_fk;"
                    "ALTER TABLE sales.child ADD CONSTRAINT restrictive_fk FOREIGN KEY(id)"
                    " REFERENCES sales.orders(id) ON DELETE RESTRICT"
                )
                restricted = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    plan,
                    {"id": 1, "status": "ordinary"},
                    preview=False,
                    expected=1,
                    max_rows=1,
                    expected_identity=expected_identity,
                )
                assert restricted.status == "succeeded"
                assert await db.fetchval("SELECT status FROM sales.orders WHERE id=1") == "ordinary"
                assert await db.fetchval("SELECT status FROM sales.child WHERE id=1") == "child"

                # The next checks must reject source-owned expressions before
                # invoking them, rather than trying them and trusting rollback.
                async def reject_change(checked: Plan = plan) -> None:
                    for preview_mode in (True, False):
                        result = await execute_postgres_action(
                            cfg,
                            Secret(password),
                            policy,
                            checked,
                            {"id": 1, "status": "blocked"},
                            preview=preview_mode,
                            expected=None if preview_mode else 1,
                            max_rows=1,
                            expected_identity=expected_identity,
                        )
                        assert result.code == "action_sql_forbidden"
                    assert (
                        await db.fetchval("SELECT status FROM sales.orders WHERE id=1")
                        == "ordinary"
                    )
                    assert await db.fetchval("SELECT status FROM sales.child WHERE id=1") == "child"

                await db.execute(
                    "CREATE TABLE sales.effects(value text);"
                    "CREATE FUNCTION sales.record_effect(v text) RETURNS boolean LANGUAGE plpgsql "
                    "VOLATILE AS $$BEGIN INSERT INTO sales.effects VALUES(v); RETURN true; END$$;"
                    "ALTER TABLE sales.orders ADD CONSTRAINT custom_check "
                    "CHECK(sales.record_effect(status)) NOT VALID"
                )
                await db.execute(f"GRANT INSERT ON sales.effects TO {username}")  # noqa:S608
                await reject_change()
                assert await db.fetchval("SELECT count(*) FROM sales.effects") == 0
                await db.execute("ALTER TABLE sales.orders DROP CONSTRAINT custom_check")
                await db.execute(
                    "ALTER TABLE sales.orders ENABLE ROW LEVEL SECURITY;"
                    "CREATE POLICY fixture_rls ON sales.orders USING (status<>'denied')"
                )
                await reject_change()
                await db.execute(
                    "DROP POLICY fixture_rls ON sales.orders;"
                    "ALTER TABLE sales.orders DISABLE ROW LEVEL SECURITY;"
                    "CREATE INDEX fixture_expression ON sales.orders ((lower(status)))"
                )
                await reject_change()
                await db.execute(
                    "DROP INDEX sales.fixture_expression;"
                    "CREATE INDEX fixture_partial ON sales.orders(id) WHERE status<>'ignored'"
                )
                await reject_change()
                await db.execute("DROP INDEX sales.fixture_partial")

                await db.execute(
                    "CREATE DOMAIN sales.fixture_domain AS text;"
                    "ALTER TABLE sales.orders ADD COLUMN typed sales.fixture_domain"
                )
                expanded_shape = TableShape(
                    "sales", "orders", frozenset({"id", "status", "typed"}), ("id",)
                )
                expanded_plan = parse_action(
                    "UPDATE sales.orders SET status=:status WHERE id=:id",
                    "postgresql",
                    "sales.orders",
                    expanded_shape,
                    schemas,
                )
                await reject_change(expanded_plan)
                await db.execute(
                    "ALTER TABLE sales.orders DROP COLUMN typed;"
                    "ALTER TABLE sales.orders ADD COLUMN typed text"
                    " GENERATED ALWAYS AS (upper(status)) STORED"
                )
                await reject_change(expanded_plan)
                await db.execute("ALTER TABLE sales.orders DROP COLUMN typed")

                # Sequence start is not transactional when nextval is used.
                # Omitted defaults must be blocked before any nextval or INSERT.
                await db.execute(
                    "CREATE SEQUENCE sales.guard_sequence START WITH 41;"
                    "ALTER TABLE sales.orders ADD COLUMN counter bigint;"
                    "ALTER TABLE sales.orders ALTER COLUMN counter"
                    " SET DEFAULT nextval('sales.guard_sequence')"
                )
                await db.execute(f"GRANT USAGE ON SEQUENCE sales.guard_sequence TO {username}")  # noqa:S608
                before_seq = await db.fetchrow(
                    "SELECT last_value,is_called FROM sales.guard_sequence"
                )
                assert before_seq is not None and not before_seq["is_called"]
                counter_shape = TableShape(
                    "sales",
                    "orders",
                    frozenset({"id", "status", "counter"}),
                    ("id",),
                )
                insertion = parse_action(
                    "INSERT INTO sales.orders (id,status) VALUES (:id,:status)",
                    "postgresql",
                    "sales.orders",
                    counter_shape,
                    schemas,
                )
                for preview_mode in (True, False):
                    result = await execute_postgres_action(
                        cfg,
                        Secret(password),
                        policy,
                        insertion,
                        {"id": 3, "status": "blocked"},
                        preview=preview_mode,
                        expected=None if preview_mode else 1,
                        max_rows=1,
                        expected_identity=expected_identity,
                    )
                    assert result.code == "action_sql_forbidden"
                    assert await db.fetchval("SELECT count(*) FROM sales.orders WHERE id=3") == 0
                    assert (
                        await db.fetchrow("SELECT last_value,is_called FROM sales.guard_sequence")
                        == before_seq
                    )

                explicit_schema = {
                    "properties": schemas["properties"] | {"counter": {"type": "integer"}}
                }
                explicit_insert = parse_action(
                    "INSERT INTO sales.orders (id,status,counter) VALUES (:id,:status,:counter)",
                    "postgresql",
                    "sales.orders",
                    counter_shape,
                    explicit_schema,
                )
                for preview_mode in (True, False):
                    result = await execute_postgres_action(
                        cfg,
                        Secret(password),
                        policy,
                        explicit_insert,
                        {"id": 3, "status": "valid", "counter": 99},
                        preview=preview_mode,
                        expected=None if preview_mode else 1,
                        max_rows=1,
                        expected_identity=expected_identity,
                    )
                    assert result.status == "succeeded" and result.affected == 1
                    assert await db.fetchval("SELECT count(*) FROM sales.orders WHERE id=3") == (
                        0 if preview_mode else 1
                    )
                    assert (
                        await db.fetchrow("SELECT last_value,is_called FROM sales.guard_sequence")
                        == before_seq
                    )
                ordinary_update = parse_action(
                    "UPDATE sales.orders SET status=:status WHERE id=:id",
                    "postgresql",
                    "sales.orders",
                    counter_shape,
                    schemas,
                )
                updated = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    ordinary_update,
                    {"id": 3, "status": "updated"},
                    preview=False,
                    expected=1,
                    max_rows=1,
                    expected_identity=expected_identity,
                )
                assert updated.status == "succeeded"
                assert await db.fetchval("SELECT counter FROM sales.orders WHERE id=3") == 99
                assert (
                    await db.fetchrow("SELECT last_value,is_called FROM sales.guard_sequence")
                    == before_seq
                )
                ordinary_delete = parse_action(
                    "DELETE FROM sales.orders WHERE id=:id",
                    "postgresql",
                    "sales.orders",
                    counter_shape,
                    schemas,
                )
                deleted = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    ordinary_delete,
                    {"id": 3},
                    preview=False,
                    expected=1,
                    max_rows=1,
                    expected_identity=expected_identity,
                )
                assert deleted.status == "succeeded"
                assert (
                    await db.fetchrow("SELECT last_value,is_called FROM sales.guard_sequence")
                    == before_seq
                )
                assert await db.fetchval("SELECT count(*) FROM sales.effects") == 0
                assert await db.fetchval("SELECT status FROM sales.child WHERE id=1") == "child"
                await db.execute(
                    "CREATE FUNCTION sales.record_default() RETURNS bigint LANGUAGE plpgsql "
                    "VOLATILE AS $$BEGIN INSERT INTO sales.effects VALUES('default');"
                    " RETURN 42; END$$;"
                    "ALTER TABLE sales.orders ALTER COLUMN counter"
                    " SET DEFAULT sales.record_default()"
                )
                result = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    insertion,
                    {"id": 3, "status": "blocked"},
                    preview=False,
                    expected=1,
                    max_rows=1,
                    expected_identity=expected_identity,
                )
                assert result.code == "action_sql_forbidden"
                result = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    explicit_insert,
                    {"id": 3, "status": "explicit", "counter": 99},
                    preview=True,
                    expected=None,
                    max_rows=1,
                    expected_identity=expected_identity,
                )
                assert result.status == "succeeded"
                assert await db.fetchval("SELECT count(*) FROM sales.effects") == 0
                assert await db.fetchval("SELECT count(*) FROM sales.orders WHERE id=3") == 0

                # A native identity column has its own implicit sequence even
                # without a normal attrdef. BY DEFAULT explicit values are safe;
                # GENERATED ALWAYS remains unsupported.
                await db.execute(
                    "ALTER TABLE sales.orders DROP COLUMN counter;"
                    "ALTER TABLE sales.orders ADD COLUMN counter bigint"
                    " GENERATED BY DEFAULT AS IDENTITY"
                )
                assert (
                    await db.fetchval("SELECT pg_get_serial_sequence('sales.orders','counter')")
                    == "sales.orders_counter_seq"
                )
                identity_seq = await db.fetchrow(
                    "SELECT last_value,is_called FROM sales.orders_counter_seq"
                )
                result = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    insertion,
                    {"id": 3, "status": "blocked"},
                    preview=True,
                    expected=None,
                    max_rows=1,
                    expected_identity=expected_identity,
                )
                assert result.code == "action_sql_forbidden"
                result = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    explicit_insert,
                    {"id": 3, "status": "explicit", "counter": 101},
                    preview=True,
                    expected=None,
                    max_rows=1,
                    expected_identity=expected_identity,
                )
                assert result.status == "succeeded"
                assert await db.fetchval("SELECT count(*) FROM sales.orders WHERE id=3") == 0
                assert (
                    await db.fetchrow("SELECT last_value,is_called FROM sales.orders_counter_seq")
                    == identity_seq
                )
                await db.execute(
                    "ALTER TABLE sales.orders ALTER COLUMN counter SET GENERATED ALWAYS"
                )
                result = await execute_postgres_action(
                    cfg,
                    Secret(password),
                    policy,
                    explicit_insert,
                    {"id": 3, "status": "blocked", "counter": 101},
                    preview=True,
                    expected=None,
                    max_rows=1,
                    expected_identity=expected_identity,
                )
                assert result.code == "action_sql_forbidden"
                assert (
                    await db.fetchrow("SELECT last_value,is_called FROM sales.orders_counter_seq")
                    == identity_seq
                )
            finally:
                await db.close()
        finally:
            await admin.execute(f"DROP DATABASE IF EXISTS {database}")  # noqa:S608
            await admin.execute(f"DROP ROLE IF EXISTS {username}")  # noqa:S608
            await admin.close()

    run(body())
