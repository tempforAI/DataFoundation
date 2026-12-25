"""Real PG same-session action binding under schema-name ABA and privilege limits."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID

import asyncpg
import pytest

from datafoundation.actions.sql import Plan, TableShape, parse_action
from datafoundation.config import Secret
from datafoundation.connect import action_postgres, postgres
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.native_identity import (
    BoundIdentity,
    RelationIdentity,
    read_database_identity,
)
from datafoundation.connect.source import PostgresConfig
from datafoundation.connect.source_slots import SourceSlots
from tests.support.metadb import run

pytest_plugins = ["tests.live.connect.test_postgres_probe"]


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("06:C-32")
@pytest.mark.req("06:C-33")
def test_bound_native_view_rejects_schema_aba_and_untrusted_ddl(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
    live_dsn: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, policy, _, _ = target
    monkeypatch.setattr(action_postgres, "pin_target", getattr(postgres, "pin_target"))  # noqa:B009

    async def body() -> None:
        native = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        try:
            assert (
                config.username.startswith("reader_")
                and config.username.replace("_", "").isalnum()
                and config.database.startswith("customer_")
                and config.database.replace("_", "").isalnum()
            )
            privileges = await native.fetchrow(
                "SELECT rolsuper,rolcreatedb,rolcreaterole FROM pg_roles WHERE rolname=$1",
                config.username,
            )
            assert privileges is not None and not any(privileges.values())
            assert await native.fetchval(
                "SELECT has_database_privilege($1,current_database(),'TEMP')",
                config.username,
            )
            await native.execute(
                "CREATE SCHEMA replacement; CREATE TABLE replacement.orders"
                "(id integer PRIMARY KEY,amount numeric(12,2),note text);"
                "INSERT INTO replacement.orders VALUES(1,999,'replacement');"
                "CREATE SCHEMA guard_observation;"
                "CREATE TABLE guard_observation.effects(kind text);"
                "CREATE SEQUENCE guard_observation.trigger_calls START 1;"
                "CREATE SEQUENCE guard_observation.ddl_calls START 1;"
                "CREATE FUNCTION guard_observation.observe_wrong() RETURNS trigger LANGUAGE plpgsql"
                " AS $$BEGIN PERFORM nextval('guard_observation.trigger_calls');"
                " INSERT INTO guard_observation.effects VALUES('wrong'); RETURN NULL; END$$;"
                "CREATE TRIGGER wrong_table BEFORE UPDATE ON replacement.orders"
                " FOR EACH STATEMENT EXECUTE FUNCTION guard_observation.observe_wrong()"
            )
            await native.execute(
                f"GRANT USAGE ON SCHEMA replacement,guard_observation TO {config.username}"
            )  # noqa:S608
            await native.execute(
                f"GRANT SELECT,INSERT,UPDATE,DELETE ON public.orders,replacement.orders "
                f"TO {config.username}"
            )  # noqa:S608
            await native.execute(
                f"GRANT INSERT ON guard_observation.effects TO {config.username};"
                "GRANT USAGE ON SEQUENCE guard_observation.trigger_calls,"
                "guard_observation.ddl_calls"
                f" TO {config.username}"
            )  # noqa:S608
            db_identity = await read_database_identity(native)
            oid = await native.fetchval("SELECT 'public.orders'::regclass::oid::bigint")
            identity = RelationIdentity.parse(db_identity, oid)
            assert identity is not None
            expected = identity.bind(1)
            shape = TableShape("public", "orders", frozenset({"id", "amount", "note"}), ("id",))
            params = {"properties": {"id": {"type": "integer"}, "amount": {"type": "number"}}}
            plan = parse_action(
                "UPDATE public.orders SET amount=:amount WHERE id=:id",
                "postgresql",
                "public.orders",
                shape,
                params,
            )
            original = action_postgres._bind_temp_target
            slots = SourceSlots()
            # Test-only local capacity keys; native PG connection/DDL is real.

            tenant, source = UUID(int=101), UUID(int=102)

            async def call(amount: int, *, preview: bool = False) -> action_postgres.NativeResult:
                lease = await slots.acquire(tenant, source, 1, timeout_s=0)
                return await action_postgres.execute_postgres_action(
                    config,
                    password,
                    policy,
                    plan,
                    {"id": 1, "amount": Decimal(amount)},
                    preview=preview,
                    expected=None if preview else 1,
                    max_rows=1,
                    expected_identity=expected,
                    source_lease=lease,
                )

            async def no_wrong_effects() -> None:
                assert not await native.fetchval(
                    "SELECT is_called FROM guard_observation.trigger_calls"
                )
                assert await native.fetchval("SELECT count(*) FROM guard_observation.effects") == 0

            async def swapped_action(
                *, before_view: bool, amount: int
            ) -> action_postgres.NativeResult:
                reached, resume = asyncio.Event(), asyncio.Event()
                swapped = False

                async def paused(conn: Any, checked_plan: Plan, bound: BoundIdentity) -> Plan:
                    if before_view:
                        reached.set()
                        await resume.wait()
                        return await original(conn, checked_plan, bound)
                    result = await original(conn, checked_plan, bound)
                    reached.set()
                    await resume.wait()
                    return result

                monkeypatch.setattr(action_postgres, "_bind_temp_target", paused)
                task = asyncio.create_task(call(amount))
                try:
                    await asyncio.wait_for(reached.wait(), 3)
                    # The target relation is genuinely locked by the action.
                    # A different real connection nevertheless swaps namespaces.
                    assert await native.fetchval(
                        """SELECT EXISTS(SELECT 1 FROM pg_locks WHERE relation=$1::oid
                            AND mode='ShareRowExclusiveLock' AND granted)""",
                        oid,
                    )
                    await asyncio.wait_for(
                        native.execute(
                            "ALTER SCHEMA public RENAME TO retired_original;"
                            "ALTER SCHEMA replacement RENAME TO public"
                        ),
                        3,
                    )
                    swapped = True
                    assert (
                        await native.fetchval(
                            "SELECT 'retired_original.orders'::regclass::oid::bigint"
                        )
                        == oid
                    )
                    assert (
                        await native.fetchval("SELECT 'public.orders'::regclass::oid::bigint")
                        != oid
                    )
                    resume.set()
                    result = await task
                    # The wrong named table is never modified, even its
                    # statement trigger's nontransactional nextval is untouched.
                    assert (
                        await native.fetchval("SELECT amount FROM public.orders WHERE id=1") == 999
                    )
                    await no_wrong_effects()
                    native_amount = await native.fetchval(
                        "SELECT amount FROM retired_original.orders WHERE id=1"
                    )
                    assert native_amount == (Decimal("12.99") if before_view else amount)
                    assert slots.active_weight(tenant, source) == 0
                    return result
                finally:
                    resume.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    monkeypatch.setattr(action_postgres, "_bind_temp_target", original)
                    if swapped:
                        await native.execute(
                            "ALTER SCHEMA public RENAME TO replacement;"
                            "ALTER SCHEMA retired_original RENAME TO public"
                        )

            wrong_binding = await swapped_action(before_view=True, amount=101)
            assert wrong_binding.code == "action_changed" and wrong_binding.status == "failed"
            stable_binding = await swapped_action(before_view=False, amount=102)
            assert stable_binding.status == "succeeded" and stable_binding.affected == 1
            assert await native.fetchval("SELECT amount FROM public.orders WHERE id=1") == 102
            await no_wrong_effects()

            # Preview on the verified normal relation rolls back and closes.
            trial = await call(103, preview=True)
            assert trial.status == "succeeded" and trial.affected == 1
            assert await native.fetchval("SELECT amount FROM public.orders WHERE id=1") == 102

            # The temporary relation is never a SECURITY DEFINER elevation.
            await native.execute(f"REVOKE UPDATE ON public.orders FROM {config.username}")  # noqa:S608
            assert not await native.fetchval(
                "SELECT has_table_privilege($1,'public.orders','UPDATE')",
                config.username,
            )
            denied = await call(104)
            assert denied.status == "failed"
            assert await native.fetchval("SELECT amount FROM public.orders WHERE id=1") == 102
            await native.execute(f"GRANT UPDATE ON public.orders TO {config.username}")  # noqa:S608

            # Existing source-owned DDL event code must not run during temp creation.
            # Its sequence would change even if the DDL transaction rolls back.
            await native.execute(
                "CREATE FUNCTION guard_observation.observe_ddl()"
                " RETURNS event_trigger LANGUAGE plpgsql"
                " AS $$BEGIN PERFORM nextval('guard_observation.ddl_calls');"
                " INSERT INTO guard_observation.effects VALUES('ddl'); END$$;"
                "CREATE EVENT TRIGGER guard_ddl ON ddl_command_start"
                " EXECUTE FUNCTION guard_observation.observe_ddl()"
            )
            denied = await call(105)
            assert denied.code == "action_sql_forbidden" and denied.status == "failed"
            assert not await native.fetchval("SELECT is_called FROM guard_observation.ddl_calls")
            await no_wrong_effects()
            await native.execute("DROP EVENT TRIGGER guard_ddl")

            # Ordinary roles without TEMP are denied rather than reverting to
            # a qualified table name or requesting extra source permissions.
            await native.execute(f"REVOKE TEMP ON DATABASE {config.database} FROM PUBLIC")  # noqa:S608
            assert not await native.fetchval(
                "SELECT has_database_privilege($1,current_database(),'TEMP')",
                config.username,
            )
            no_temp = await call(106)
            assert no_temp.code == "action_sql_forbidden" and no_temp.status == "failed"
            assert await native.fetchval("SELECT amount FROM public.orders WHERE id=1") == 102
            assert (
                await native.fetchval(
                    "SELECT count(*) FROM pg_class WHERE relpersistence='t'"
                    " AND left(relname,11)='_df_action_'"
                )
                == 0
            )
            assert slots.active_weight(tenant, source) == 0
            await no_wrong_effects()
        finally:
            await native.close()

    run(body())
