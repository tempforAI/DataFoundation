"""Actual PG source DDL -> worker metadata -> dataset/policy drift, no business-row mount."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from uuid import UUID, uuid4

import asyncpg
import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, Settings
from datafoundation.connect import postgres, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.gateway.rewrite import CatalogEntry, GatewayError, rewrite
from datafoundation.jobs.queue import Job, claim, enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("06:C-08")
def test_real_source_ddl_marks_only_matching_dataset_and_hides_removed_column(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    live_dsn: Callable[[str], str],
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, policy, _, _ = target
    monkeypatch.setattr(service, "pin_target", vars(postgres)["pin_target"])
    master = Secret(base64.b64encode(bytes(range(32))).decode())
    settings = Settings(
        Role.SERVER,
        {
            "DF_DEPLOY_MODE": "single",
            "DF_DB_URL": Secret("postgresql://unit@meta.example:5432/unit"),
            "DF_DB_ADMIN_URL": Secret("postgresql://unit@meta-admin.example:5432/unit"),
            "DF_EGRESS_ALLOW": (),
            "DF_MASTER_KEY": master,
            "DF_MASTER_KEY_PREVIOUS": None,
        },
    )

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, master)
        tenant, other = await new_tenant(db), await new_tenant(db)
        owner, outsider = (
            await new_member(db, tenant, identity="owner"),
            await new_member(db, other, identity="owner"),
        )
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        principal, outsider_principal = (
            await resolve_session(db, owner.token),
            await resolve_session(db, outsider.token),
        )
        # The non-matching registered table is a real accessible source table.
        seed = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        try:
            await seed.execute(
                "CREATE TABLE public.other_orders(id integer PRIMARY KEY, "
                "amount numeric(12,2), note text)"
            )
            assert config.username.startswith("reader_") and config.username[7:].isalnum()
            await seed.execute(f"GRANT SELECT ON public.other_orders TO {config.username}")  # noqa: S608
        finally:
            await seed.close()
        svc = service.SourceService(db, master, policy)
        source = await svc.create(
            principal, DatabaseSource("orders", "Orders", "postgresql", config), password
        )
        unrelated = await svc.create(
            principal, DatabaseSource("orders2", "Other source", "postgresql", config), password
        )
        outsider_source = await svc.create(
            outsider_principal, DatabaseSource("orders", "Orders", "postgresql", config), password
        )
        assert (await svc.test(principal, source.id)).ok
        await svc.enable(principal, source.id)
        registry = Registry()
        register_discovery(registry, settings)
        entry = registry.get("source_discovery")
        assert entry is not None

        async def complete(job: Job) -> dict[str, object]:
            result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """UPDATE df.df_jobs SET status='done',finished_at=clock_timestamp(),
                    locked_by='',locked_until=NULL WHERE id=$1""",
                    job.id,
                )
            assert result is not None
            return dict(result)

        async def next_job(seq: int) -> tuple[Job, UUID]:
            batch = uuid4()
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.source_discoveries(id,tenant_id,source_id,seq,config_version)
                    VALUES($1,$2,$3,$4,1)""",
                    batch,
                    tenant,
                    source.id,
                    seq,
                )
                queued = await enqueue(
                    tx,
                    tenant_id=tenant,
                    kind="source_discovery",
                    target_id=source.id,
                    idempotency_key=f"source-discovery:{batch}",
                    payload={"discovery_id": str(batch), "config_version": 1},
                )
                assert queued is not None
                await tx.execute(
                    "UPDATE df.source_discoveries SET job_id=$2 WHERE id=$1", batch, queued
                )
                await tx.execute(
                    "UPDATE df.sources SET discovery_status='running' WHERE id=$1", source.id
                )
            job = await claim(db, ("source_discovery",), 2, "worker-synthetic")
            assert job is not None and job.id == queued
            return job, batch

        initial = await claim(db, ("source_discovery",), 2, "worker-synthetic")
        assert initial is not None
        assert await complete(initial) == {
            "object_count": 2,
            "column_count": 6,
            "truncated": False,
        }

        dataset, different_source, different_table, other_dataset = (uuid4() for _ in range(4))
        ids = [uuid4() for _ in range(3)]
        # Register an exact direct-table mapping using synthetic fixtures; no native source attach.
        for tid, oid, source_id, dsid, name, table in (
            (tenant, owner.user_id, source.id, dataset, "orders", "orders"),
            (tenant, owner.user_id, unrelated.id, different_source, "other_source", "orders"),
            (tenant, owner.user_id, source.id, different_table, "other_table", "other_orders"),
            (other, outsider.user_id, outsider_source.id, other_dataset, "orders", "orders"),
        ):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,source_id,
                    physical,owner_id)
                    VALUES($1,$2,'sales',$3,'federated','table',$4,$5::jsonb,$6)""",
                    dsid,
                    tid,
                    name,
                    source_id,
                    json.dumps({"schema": "public", "table": table}),
                    oid,
                )
                for idx, (name, raw, logical, native, sensitivity) in enumerate(
                    (
                        ("id", "id", "integer", "INTEGER", "public"),
                        ("cost", "amount", "decimal(12,2)", "DECIMAL(12,2)", "masked"),
                        ("hidden_alias", "note", "string", "VARCHAR", "secret"),
                    ),
                    1,
                ):
                    await tx.execute(
                        """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                        source_column,logical_type,engine_type,sensitivity)
                        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                        ids[idx - 1] if dsid == dataset else uuid4(),
                        tid,
                        dsid,
                        idx,
                        name,
                        raw,
                        logical,
                        native,
                        sensitivity,
                    )
        async with db.in_tenant(tenant) as tx:
            before_version = await tx.fetchval("SELECT policy_version FROM df.tenants")
        admin = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        try:
            await admin.execute("""
                ALTER TABLE public.orders DROP COLUMN note;
                ALTER TABLE public.orders ALTER COLUMN amount TYPE integer;
                ALTER TABLE public.orders ADD COLUMN private_new text
            """)
            job, batch = await next_job(2)
            assert await complete(job) == {
                "object_count": 2,
                "column_count": 6,
                "truncated": False,
            }
            async with db.in_tenant(tenant) as tx:
                row = await tx.fetchrow(
                    "SELECT schema_drift::text FROM df.datasets WHERE id=$1", dataset
                )
                assert row is not None
                details = json.loads(row["schema_drift"])
                assert details == {
                    "reason": "source_schema_changed",
                    "discovery_id": str(batch),
                    "table_removed": False,
                    "primary_key_changed": False,
                    "columns_added": True,
                    "removed_column_ids": [str(ids[2])],
                    "changed_type_column_ids": [str(ids[1])],
                }
                assert not any(
                    name in row["schema_drift"]
                    for name in ("note", "hidden_alias", "amount", "private_new")
                )
                assert (
                    await tx.fetchval("SELECT policy_version FROM df.tenants") == before_version + 1
                )
                assert await tx.fetchval(
                    "SELECT removed_at IS NOT NULL FROM df.dataset_columns WHERE id=$1", ids[2]
                )
                assert await tx.fetchval(
                    "SELECT removed_at IS NULL FROM df.dataset_columns WHERE id=$1", ids[1]
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.datasets WHERE id=ANY($1::uuid[]) "
                        "AND schema_drift IS NULL",
                        [different_source, different_table],
                    )
                    == 2
                )
                note = await tx.fetchrow(
                    """SELECT user_id,title,body,ref_id FROM df.notifications
                    WHERE kind='schema_drift' AND ref_id=$1""",
                    str(dataset),
                )
                assert note is not None and note["user_id"] == owner.user_id
                assert "hidden_alias" not in note["body"] and "private_new" not in note["body"]
                snapshot = await load_snapshot_tx(tx, tenant, owner.user_id, "sql")
                ds = next(d for d in snapshot.datasets if d.id == dataset)
                assert next(c for c in ds.columns if c.id == ids[2]).removed
                # Actual gateway AST/policy from PG snapshot; trusted catalog test mapping only.
                mapping = {"sales.orders": CatalogEntry(ds, ("memory", "main", "orders_fixture"))}
                with pytest.raises(GatewayError, match="column_not_found"):
                    rewrite(
                        "SELECT hidden_alias FROM sales.orders",
                        mapping,
                        snapshot.principal,
                        snapshot.grants,
                        SYSTEM_CLOCK.now(),
                        max_rows=20,
                    )
            async with db.in_tenant(other) as tx:
                assert await tx.fetchval(
                    "SELECT schema_drift IS NULL FROM df.datasets WHERE id=$1", other_dataset
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.notifications WHERE kind='schema_drift'"
                    )
                    == 0
                )

            # Returning a source column does not resurrect its old grants.
            await admin.execute("ALTER TABLE public.orders ADD COLUMN note text")
            job, _ = await next_job(3)
            assert (await complete(job))["column_count"] == 7
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval(
                    "SELECT removed_at IS NOT NULL FROM df.dataset_columns WHERE id=$1", ids[2]
                )
                assert (
                    await tx.fetchval("SELECT policy_version FROM df.tenants") == before_version + 1
                )

            # Force a real truncated catalog (1001 columns); a true drop during
            # partial discovery must not invalidate the registered active column.
            columns = ",".join(f"c{i} integer" for i in range(1001))
            await admin.execute(f"CREATE TABLE public.wide({columns})")  # noqa: S608
            await admin.execute(f"GRANT SELECT ON public.wide TO {config.username}")  # noqa: S608
            await admin.execute("ALTER TABLE public.orders DROP COLUMN id")
            job, _ = await next_job(4)
            assert (await complete(job))["truncated"] is True
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval(
                    "SELECT removed_at IS NULL FROM df.dataset_columns WHERE id=$1", ids[0]
                )
                assert (
                    await tx.fetchval("SELECT policy_version FROM df.tenants") == before_version + 1
                )
            # Next complete scan proves absence independently of the partial previous
            # snapshot, without inventing a primary-key change from incomplete metadata.
            await admin.execute("DROP TABLE public.wide")
            job, batch = await next_job(5)
            assert (await complete(job))["truncated"] is False
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval(
                    "SELECT removed_at IS NOT NULL FROM df.dataset_columns WHERE id=$1", ids[0]
                )
                current = json.loads(
                    await tx.fetchval(
                        "SELECT schema_drift::text FROM df.datasets WHERE id=$1", dataset
                    )
                )
                assert current["removed_column_ids"] == sorted((str(ids[0]), str(ids[2])))
                assert current["discovery_id"] == str(batch) and not current["primary_key_changed"]
                assert (
                    await tx.fetchval("SELECT policy_version FROM df.tenants") == before_version + 2
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.notifications WHERE kind='schema_drift' "
                        "AND ref_id=$1",
                        str(dataset),
                    )
                    == 2
                )
        finally:
            await admin.close()

    run(with_db(migrated_db, body))
