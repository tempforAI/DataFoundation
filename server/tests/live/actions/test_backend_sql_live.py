from __future__ import annotations

import ipaddress
import json
import secrets
from collections.abc import Callable
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest

from datafoundation.actions.backend import ProductionBackend
from datafoundation.actions.runs import Actions, Caller
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import action_postgres
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.repository import create_database_source
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext
from datafoundation.jobs.runtime import build_registry
from datafoundation.store import Database
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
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
                )
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                    )
                    await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
                    source = await create_database_source(
                        tx,
                        tenant,
                        owner.user_id,
                        DatabaseSource(
                            "orders", "Orders", "postgresql", config, allow_actions=True
                        ),
                        settings.master_key,
                        Secret(password),
                    )
                    await tx.execute(
                        "UPDATE df.sources SET lifecycle='enabled' WHERE id=$1", source
                    )
                    discovery = uuid4()
                    obj = uuid4()
                    await tx.execute(
                        """INSERT INTO df.source_discoveries
                        (id,tenant_id,source_id,seq,status,config_version)
                        VALUES($1,$2,$3,1,'succeeded',1)""",
                        discovery,
                        tenant,
                        source,
                    )
                    await tx.execute(
                        """INSERT INTO df.source_objects(id,tenant_id,discovery_id,schema_name,
                        object_name,object_kind,primary_key)
                        VALUES($1,$2,$3,'sales','orders','table',ARRAY['id'])""",
                        obj,
                        tenant,
                        discovery,
                    )
                    await tx.execute(
                        """INSERT INTO df.source_object_columns(tenant_id,object_id,ordinal,name,
                        native_type,logical_type) VALUES($1,$2,1,'id','integer','integer'),
                        ($1,$2,2,'status','text','string')""",
                        tenant,
                        obj,
                    )
                    action = uuid4()
                    schema = {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["id", "status"],
                        "properties": {
                            "id": {"type": "integer"},
                            "status": {"type": "string", "maxLength": 20, "x-df-sensitive": True},
                        },
                    }
                    await tx.execute(
                        """INSERT INTO df.actions(id,tenant_id,key,name,description,source_id,
                        target,
                        params_schema,confirm_template,enabled,owner_id,max_affected_rows)
                        VALUES($1,$2,'ship','Ship','Synthetic SQL action',$3,$4::jsonb,$5::jsonb,
                        'Ship {{params.id}}',true,$6,1)""",
                        action,
                        tenant,
                        source,
                        json.dumps(
                            {
                                "kind": "sql",
                                "statement": "UPDATE sales.orders SET status=:status WHERE id=:id",
                                "target_table": "sales.orders",
                                "where_mode": "key",
                            }
                        ),
                        json.dumps(schema),
                        owner.user_id,
                    )

                async def fixture_pin(policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
                    assert host == "127.0.0.1" and port == source_port
                    return PinnedTarget(host, ipaddress.ip_address(host), port)

                monkeypatch.setattr(action_postgres, "pin_target", fixture_pin)
                service = Actions(db, settings.master_key, ProductionBackend(db, settings))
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
                assert await target.fetchval("SELECT status FROM sales.orders WHERE id=1") == "new"
                assert await service.execute_job(JobContext(db, job, SYSTEM_CLOCK)) == {
                    "status": "succeeded"
                }
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, job, "done", result=result)
            finally:
                await target.close()
        finally:
            await admin.execute(f"DROP DATABASE IF EXISTS {database}")  # noqa:S608
            await admin.execute(f"DROP ROLE IF EXISTS {username}")  # noqa:S608
            await admin.close()

    run(with_db(migrated_db, body))
