from __future__ import annotations

import ipaddress
import secrets
from collections.abc import Callable
from dataclasses import replace
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import httpx
import pytest

from datafoundation.actions.backend import ProductionBackend
from datafoundation.actions.definitions import Definition, Definitions
from datafoundation.actions.params import ActionFailure
from datafoundation.actions.routes import router as actions_router
from datafoundation.actions.runs import Actions, Caller
from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import action_postgres, postgres
from datafoundation.connect import service as source_service
from datafoundation.connect.catalog_read import CatalogRead
from datafoundation.connect.catalog_refresh import CatalogRefresh, DirectRefreshBody
from datafoundation.connect.catalog_registration import CatalogRegistration, DatasetRegistration
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.connect.source_slots import SOURCE_SLOTS
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.jobs.runtime import build_registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("06:C-32")
@pytest.mark.req("06:C-33")
def test_durable_concrete_sql_action_live(
    migrated_db: MetaDb, live_dsn: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    source_dsn = live_dsn("pg16")
    url = urlsplit(source_dsn)
    assert url.hostname == "127.0.0.1" and url.port
    source_port = url.port
    database = "durable_action_" + uuid4().hex
    username = "durable_writer_" + uuid4().hex
    password = secrets.token_hex(24)

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        admin = await asyncpg.connect(source_dsn)
        try:
            await admin.execute(f"CREATE ROLE {username} LOGIN PASSWORD '{password}'")  # noqa:S608
            await admin.execute(f"CREATE DATABASE {database}")  # noqa:S608
            target = await asyncpg.connect(source_dsn, database=database)
            try:
                await target.execute(
                    "CREATE SCHEMA sales; CREATE TABLE sales.orders"
                    "(id integer PRIMARY KEY,status text)"
                )
                await target.execute("INSERT INTO sales.orders VALUES(1,'old')")
                await target.execute(f"GRANT USAGE ON SCHEMA sales TO {username}")  # noqa:S608
                await target.execute(f"GRANT SELECT,UPDATE ON sales.orders TO {username}")  # noqa:S608
                tenant = await new_tenant(db)
                owner = await new_member(db, tenant, identity="owner")
                config = PostgresConfig(
                    host="127.0.0.1",
                    port=source_port,
                    database=database,
                    username=username,
                    sslmode="disable",
                    schemas=("sales",),
                )
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                    )
                    await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")

                async def fixture_pin(policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
                    assert host == "127.0.0.1" and port == source_port
                    return PinnedTarget(host, ipaddress.ip_address(host), port)

                action_pins: list[tuple[str, int]] = []

                async def write_pin(policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
                    action_pins.append((host, port))
                    return await fixture_pin(policy, host, port)

                monkeypatch.setattr(action_postgres, "pin_target", write_pin)
                monkeypatch.setattr(postgres, "pin_target", fixture_pin)
                monkeypatch.setattr(source_service, "pin_target", fixture_pin)
                principal = await resolve_session(db, owner.token)
                source_service_instance = source_service.SourceService(
                    db, settings.master_key, EgressPolicy("single")
                )
                source_view = await source_service_instance.create(
                    principal,
                    DatabaseSource(
                        "orders",
                        "Orders",
                        "postgresql",
                        config,
                        allow_actions=True,
                        max_concurrency=1,
                    ),
                    Secret(password),
                )
                source = source_view.id
                assert (await source_service_instance.test(principal, source)).ok
                await source_service_instance.enable(principal, source)
                discovery_registry = Registry()
                register_discovery(discovery_registry, settings)
                discovery_entry = discovery_registry.get("source_discovery")
                assert discovery_entry is not None
                discovery_job = await claim(db, ("source_discovery",), 2, "sql-fixture-worker")
                assert discovery_job is not None
                detected = await discovery_entry.handler(
                    JobContext(db, discovery_job, SYSTEM_CLOCK)
                )
                assert detected is not None and detected["object_count"] == 1
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, discovery_job, "done", result=detected)
                    actual_pk = await tx.fetchval(
                        "SELECT primary_key FROM df.source_objects WHERE object_name='orders'"
                    )
                    assert actual_pk == ["id"]
                schema = {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "status"],
                    "properties": {
                        "id": {"type": "integer"},
                        "status": {"type": "string", "maxLength": 20, "x-df-sensitive": True},
                    },
                }
                definition = Definition(
                    "ship",
                    "Ship",
                    "Synthetic SQL action",
                    source,
                    {
                        "kind": "sql",
                        "statement": "UPDATE sales.orders SET status=:status WHERE id=:id",
                        "target_table": "sales.orders",
                        "where_mode": "key",
                    },
                    schema,
                    "Ship {{params.id}}",
                    max_affected_rows=1,
                )
                defs = Definitions(db)
                action = await defs.create(principal, definition)
                assert (await defs.get(principal, action))["target"] == definition.target
                service = Actions(db, settings.master_key, ProductionBackend(db, settings))
                trial = Caller(tenant, owner.user_id, "web", uuid4(), trial=True, author_trial=True)
                held = await SOURCE_SLOTS.acquire(tenant, source, 1, timeout_s=0)
                try:
                    with pytest.raises(ActionFailure, match="source_busy"):
                        await service.propose(trial, action, {"id": 1, "status": "new"})
                    app = create_app(settings, db, StaticReadiness(), routers=[actions_router])
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="https://df.test"
                    ) as api:
                        busy_http = await api.post(
                            f"/api/v1/actions/{action}/preview",
                            headers={
                                "cookie": f"__Host-df_session={owner.token}; __Host-df_csrf=x",
                                "x-csrf-token": "x",
                            },
                            json={"params": {"id": 1, "status": "new"}, "author_trial": True},
                        )
                        assert (
                            busy_http.status_code == 429
                            and busy_http.json()["error"]["code"] == "source_busy"
                        )
                    assert not action_pins and SOURCE_SLOTS.active_weight(tenant, source) == 1
                finally:
                    held.release()
                assert (
                    await service.propose(trial, action, {"id": 1, "status": "new"})
                ).affected == 1
                await defs.set_enabled(principal, action, True)
                caller = Caller(tenant, owner.user_id, "web", uuid4())
                preview = await service.propose(caller, action, {"id": 1, "status": "new"})
                assert preview.affected == 1 and preview.rows == (
                    {"id": 1, "status": {"before": "old", "after": "***"}},
                )
                assert await target.fetchval("SELECT status FROM sales.orders WHERE id=1") == "old"
                assert (
                    await service.confirm(caller, preview.id, confirm_irreversible=True)
                ).status == "running"
                assert await target.fetchval("SELECT status FROM sales.orders WHERE id=1") == "old"
                job = await claim(db, ("action_execute",), 2, "sql-fixture-worker")
                assert job and job.target_id == preview.id
                registry = build_registry(settings, db=db)
                entry = registry.get("action_execute")
                assert entry is not None
                result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
                assert result == {"status": "succeeded"}
                assert SOURCE_SLOTS.active_weight(tenant, source) == 0
                assert await target.fetchval("SELECT status FROM sales.orders WHERE id=1") == "new"
                assert await service.execute_job(JobContext(db, job, SYSTEM_CLOCK)) == {
                    "status": "succeeded"
                }
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, job, "done", result=result)
                # A confirmed action already in the durable queue must never
                # over-admit or retry a busy native source.
                busy_caller = replace(caller, request=uuid4())
                busy_preview = await service.propose(
                    busy_caller, action, {"id": 1, "status": "busy"}
                )
                assert (
                    await service.confirm(busy_caller, busy_preview.id, confirm_irreversible=True)
                ).status == "running"
                busy_job = await claim(db, ("action_execute",), 2, "sql-fixture-worker")
                assert busy_job is not None and busy_job.target_id == busy_preview.id
                before_pins = len(action_pins)
                held = await SOURCE_SLOTS.acquire(tenant, source, 1, timeout_s=0)
                try:
                    busy_result = await entry.handler(JobContext(db, busy_job, SYSTEM_CLOCK))
                    assert busy_result == {"status": "failed"} and len(action_pins) == before_pins
                    assert SOURCE_SLOTS.active_weight(tenant, source) == 1
                    assert (
                        await target.fetchval("SELECT status FROM sales.orders WHERE id=1") == "new"
                    )
                finally:
                    held.release()
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, busy_job, "done", result=busy_result)

                # An old durable run remains bound to its originally discovered relation,
                # even while discovery metadata has not yet observed same-shaped DROP/CREATE.
                old_oid = await target.fetchval("SELECT 'sales.orders'::regclass::oid::bigint")
                caller2 = replace(caller, request=uuid4())
                pending = await service.propose(caller2, action, {"id": 1, "status": "stale"})
                assert (
                    await service.confirm(caller2, pending.id, confirm_irreversible=True)
                ).status == "running"
                stale_job = await claim(db, ("action_execute",), 2, "sql-fixture-worker")
                assert stale_job is not None and stale_job.target_id == pending.id
                await target.execute(
                    "DROP TABLE sales.orders; CREATE TABLE sales.orders"
                    "(id integer PRIMARY KEY,status text);"
                    "INSERT INTO sales.orders VALUES(1,'replacement')"
                )
                await target.execute(f"GRANT SELECT,UPDATE ON sales.orders TO {username}")  # noqa:S608
                assert (
                    await target.fetchval("SELECT 'sales.orders'::regclass::oid::bigint") != old_oid
                )
                stale_result = await entry.handler(JobContext(db, stale_job, SYSTEM_CLOCK))
                assert stale_result == {"status": "failed"}
                assert (
                    await target.fetchval("SELECT status FROM sales.orders WHERE id=1")
                    == "replacement"
                )
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT error_code FROM df.action_runs WHERE id=$1", pending.id
                        )
                        == "action_changed"
                    )
                    assert await finish(tx, stale_job, "done", result=stale_result)
                with pytest.raises(ActionFailure, match="action_changed"):
                    await service.propose(
                        replace(caller, request=uuid4()), action, {"id": 1, "status": "bad"}
                    )
                assert (
                    await target.fetchval("SELECT status FROM sales.orders WHERE id=1")
                    == "replacement"
                )

                ticket = await source_service_instance.discover(principal, source)
                current_discovery = await claim(db, ("source_discovery",), 2, "sql-fixture-worker")
                assert current_discovery is not None and current_discovery.id == ticket.job_id
                detected = await discovery_entry.handler(
                    JobContext(db, current_discovery, SYSTEM_CLOCK)
                )
                assert detected is not None and detected["object_count"] == 1
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, current_discovery, "done", result=detected)
                    assert (
                        await tx.fetchval(
                            "SELECT config_version FROM df.sources WHERE id=$1", source
                        )
                        == 1
                    )
                with pytest.raises(ActionFailure, match="action_changed"):
                    await defs.set_enabled(principal, action, True)
                with pytest.raises(ActionFailure, match="action_changed"):
                    await defs.update(principal, action, definition, 1)
                await defs.update(principal, action, definition, 1, enabled=False)
                view = await defs.get(principal, action)
                assert (
                    view["version"] == 2
                    and not view["enabled"]
                    and view["target"] == definition.target
                )
                with pytest.raises(ActionFailure, match="action_disabled"):
                    await defs.set_enabled(principal, action, True)
                assert (
                    await service.propose(
                        replace(trial, request=uuid4()), action, {"id": 1, "status": "reviewed"}
                    )
                ).affected == 1
                await defs.set_enabled(principal, action, True)
                assert (
                    await service.propose(
                        replace(caller, request=uuid4()), action, {"id": 1, "status": "fresh"}
                    )
                ).affected == 1
                assert (
                    await target.fetchval("SELECT status FROM sales.orders WHERE id=1")
                    == "replacement"
                )

                # Register the replacement as a new logical dataset from its own
                # verified, complete discovery. Then replace it again without a
                # config version change: neither the dataset's grant nor its column
                # UUIDs may move to the third identically shaped physical relation.
                async with db.in_tenant(tenant) as tx:
                    object_id = await tx.fetchval(
                        "SELECT id FROM df.source_objects WHERE discovery_id=$1"
                        " AND object_name='orders'",
                        ticket.discovery_id,
                    )
                registration = CatalogRegistration(db)
                registered = await registration.register(
                    principal,
                    DatasetRegistration(
                        source_id=source,
                        method="table",
                        source_config_version=1,
                        object_id=object_id,
                    ),
                )
                async with db.in_tenant(tenant) as tx:
                    old_physical = await tx.fetchval(
                        "SELECT physical::text FROM df.datasets WHERE id=$1", registered.id
                    )
                    old_cols = await tx.fetch(
                        "SELECT id FROM df.dataset_columns WHERE dataset_id=$1"
                        " AND removed_at IS NULL",
                        registered.id,
                    )
                    assert old_cols
                await target.execute(
                    "DROP TABLE sales.orders; CREATE TABLE sales.orders"
                    "(id integer PRIMARY KEY,status text);"
                    "INSERT INTO sales.orders VALUES(1,'third')"
                )
                await target.execute(f"GRANT SELECT,UPDATE ON sales.orders TO {username}")  # noqa:S608
                third_ticket = await source_service_instance.discover(principal, source)
                third_job = await claim(db, ("source_discovery",), 2, "sql-fixture-worker")
                assert third_job is not None and third_job.id == third_ticket.job_id
                third_result = await discovery_entry.handler(
                    JobContext(db, third_job, SYSTEM_CLOCK)
                )
                assert third_result is not None and third_result["object_count"] == 1
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, third_job, "done", result=third_result)
                    assert (
                        await tx.fetchval(
                            "SELECT physical::text FROM df.datasets WHERE id=$1", registered.id
                        )
                        == old_physical
                    )
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.dataset_columns WHERE dataset_id=$1"
                            " AND removed_at IS NULL",
                            registered.id,
                        )
                        == 0
                    )
                    assert await tx.fetchval(
                        "SELECT count(*) FROM df.dataset_columns WHERE dataset_id=$1"
                        " AND id=ANY($2::uuid[]) AND removed_at IS NOT NULL",
                        registered.id,
                        [row["id"] for row in old_cols],
                    ) == len(old_cols)
                    current_policy = await tx.fetchval("SELECT policy_version FROM df.tenants")
                    third_object = await tx.fetchval(
                        "SELECT id FROM df.source_objects WHERE discovery_id=$1"
                        " AND object_name='orders'",
                        third_ticket.discovery_id,
                    )
                detail = await CatalogRead(db).detail(principal, registered.id)
                assert (
                    detail.freshness.stale
                    and not detail.columns
                    and "manage" not in detail.my_actions
                )
                assert detail.schema_drift == {"reason": "schema_changed"}
                with pytest.raises(SourceConflict, match="permission_denied"):
                    await CatalogRefresh(db).refresh(
                        principal,
                        registered.id,
                        DirectRefreshBody(
                            if_updated_at=detail.updated_at,
                            policy_version=current_policy,
                            source_config_version=1,
                        ),
                    )
                with pytest.raises(SourceConflict, match="dataset_name_taken"):
                    await registration.register(
                        principal,
                        DatasetRegistration(
                            source_id=source,
                            method="table",
                            source_config_version=1,
                            object_id=third_object,
                        ),
                    )
                assert (
                    await target.fetchval("SELECT status FROM sales.orders WHERE id=1") == "third"
                )

                foreign = await new_tenant(db)
                outsider = await new_member(db, foreign, identity="owner")
                outsider_principal = await resolve_session(db, outsider.token)
                with pytest.raises(ActionFailure, match="action_not_found"):
                    await defs.get(outsider_principal, action)
            finally:
                await target.close()
        finally:
            await admin.execute(f"DROP DATABASE IF EXISTS {database}")  # noqa:S608
            await admin.execute(f"DROP ROLE IF EXISTS {username}")  # noqa:S608
            await admin.close()

    run(with_db(migrated_db, body))
