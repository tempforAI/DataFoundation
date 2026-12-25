"""Real sealed-credential factory attach proof; no production publication."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import duckdb
import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, Settings, load_settings
from datafoundation.connect import postgres, postgres_attach, postgres_guard, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.postgres_attach import (
    AttachUnavailable,
    PreparedPostgres,
    prepare_postgres,
    verify_prepared_current,
    verify_prepared_tx,
)
from datafoundation.connect.postgres_guard import (
    guarded_relation,
    prepare_guarded,
    verify_guarded_current,
)
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.connect.source_sample import SampleAdmission, sample_object
from datafoundation.connect.source_slots import SOURCE_SLOTS
from datafoundation.engine.async_query import QueryContext
from datafoundation.engine.cache import EngineBusy
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec, open_locked_snapshot
from datafoundation.engine.federated import FederatedRuntime
from datafoundation.engine.query import QueryCanceled
from datafoundation.gateway import pg_execution
from datafoundation.gateway.assembly import create_query_assembly
from datafoundation.gateway.rewrite import CatalogEntry, GatewayError, rewrite
from datafoundation.jobs.queue import claim
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("06:C-14")
@pytest.mark.req("06:C-15")
@pytest.mark.req("06:C-44")
def test_verified_factory_native_source_identity_acl_and_stale_binding(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    live_dsn: Callable[[str], str],
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config, password, policy, _, _ = target
    from datafoundation.connect import postgres_tls

    monkeypatch.setattr(
        postgres_tls, "federated_tls_supported", lambda config: config.sslmode == "disable"
    )
    monkeypatch.setattr(service, "pin_target", vars(postgres)["pin_target"])
    settings = load_settings(
        base_env(DF_MASTER_KEY=base64.b64encode(bytes(range(32))).decode()), Role.SERVER
    )
    extension = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions"))
    if not (extension / "duckdb-extensions.lock").is_file():
        pytest.skip("verified engine extension directory required")

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        peer = await new_member(db, tenant)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            await tx.execute(
                "UPDATE df.feature_grants SET features=ARRAY['df.sql.use'] WHERE role_key='member'"
            )
        p = await resolve_session(db, owner.token)
        svc = service.SourceService(db, settings.master_key, policy)
        admin = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        try:
            await admin.execute("UPDATE public.orders SET note='13800001111' WHERE id=1")
            await admin.execute("UPDATE public.orders SET note='13900002222' WHERE id=2")
            source = await svc.create(
                p, DatabaseSource("orders", "Orders", "postgresql", config), password
            )
            assert (await svc.test(p, source.id)).ok
            await svc.enable(p, source.id)
            jobs = Registry()
            register_discovery(jobs, settings)
            entry = jobs.get("source_discovery")
            assert entry is not None
            job = await claim(db, ("source_discovery",), 2, "synthetic-attach")
            assert job is not None
            result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
            assert result is not None and result["truncated"] is False
            dataset = uuid4()
            ids = [uuid4() for _ in range(3)]
            async with db.in_tenant(tenant) as tx:
                identity = json.loads(
                    await tx.fetchval(
                        "SELECT native_identity::text FROM df.source_objects "
                        "WHERE discovery_id=$1 AND object_name='orders'",
                        UUID(job.payload["discovery_id"]),
                    )
                )
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,source_id,
                    physical,owner_id) VALUES($1,$2,'orders','orders','federated','table',
                    $3,$4::jsonb,$5)""",
                    dataset,
                    tenant,
                    source.id,
                    json.dumps(
                        {
                            "schema": "public",
                            "table": "orders",
                            "config_version": 1,
                            "discovery_id": job.payload["discovery_id"],
                            "native_identity": identity,
                        }
                    ),
                    owner.user_id,
                )
                for i, (name, raw, logical, native, sensitivity, mask) in enumerate(
                    (
                        ("id", "id", "integer", "INTEGER", "public", None),
                        ("phone", "note", "string", "VARCHAR", "masked", "mask_phone"),
                        ("cost", "amount", "decimal(12,2)", "DECIMAL(12,2)", "secret", None),
                    ),
                    1,
                ):
                    await tx.execute(
                        """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                        source_column,logical_type,engine_type,sensitivity,mask_fn)
                        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
                        ids[i - 1],
                        tenant,
                        dataset,
                        i,
                        name,
                        raw,
                        logical,
                        native,
                        sensitivity,
                        mask,
                    )
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions,row_filter) VALUES($1,'member',$2,'dataset',$3,
                    ARRAY['discover','query'],$4::jsonb)""",
                    tenant,
                    str(peer.user_id),
                    str(dataset),
                    json.dumps({"col": str(ids[0]), "op": "eq", "value": 1}),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                snapshot = await load_snapshot_tx(tx, tenant, peer.user_id, "sql")
            # Production pin remains untouched and rejects explicit loopback.
            with pytest.raises(AttachUnavailable):
                await prepare_postgres(db, settings, tenant, source.id, 1, dataset)
            # This isolated source fixture alone supplies the test-only loopback
            # pin. No environment flag or product bypass.
            monkeypatch.setattr(postgres_attach, "pin_target", vars(postgres)["pin_target"])
            prepared = await prepare_postgres(db, settings, tenant, source.id, 1, dataset)
            await verify_prepared_current(db, settings, prepared)
            assert password.reveal() not in repr(prepared)
            (tmp_path / "files" / str(tenant)).mkdir(parents=True)
            spec = SnapshotSpec(tmp_path, extension, tenant, preload=("postgres",))
            conn = open_locked_snapshot(spec, postgres_mount=prepared)
            try:
                assert prepared._password._secret is None
                await verify_prepared_current(db, settings, prepared)
                assert conn.execute(
                    "SELECT current_setting('lock_configuration'),"
                    "current_setting('enable_external_access')"
                ).fetchone() == (True, False)
                ds = next(d for d in snapshot.datasets if d.id == dataset)
                mapped = {"orders.orders": CatalogEntry(ds, ("src_orders", "public", "orders"))}
                rewritten = rewrite(
                    "SELECT id,phone FROM orders.orders",
                    mapped,
                    snapshot.principal,
                    snapshot.grants,
                    SYSTEM_CLOCK.now(),
                    max_rows=20,
                )
                cursor = conn.cursor()
                try:
                    rows = cursor.execute(rewritten.sql, dict(rewritten.parameters)).fetchall()
                    assert rows == [(1, "138****1111")]
                finally:
                    cursor.close()
                # User AST never reaches a native secret/query/attach primitive.
                for sql in (
                    "SELECT cost FROM orders.orders",
                    "SELECT * FROM postgres_query('src_orders','SELECT 1')",
                    "SELECT * FROM src_orders.public.orders",
                    "CREATE SECRET x (TYPE postgres, HOST '127.0.0.1')",
                    "ATTACH 'other' AS x (TYPE postgres)",
                ):
                    with pytest.raises(GatewayError):
                        rewrite(
                            sql,
                            mapped,
                            snapshot.principal,
                            snapshot.grants,
                            SYSTEM_CLOCK.now(),
                            max_rows=20,
                        )
                # Native defense-in-depth, not the user SQL path.
                for sql in (
                    "INSERT INTO src_orders.public.orders(id) VALUES(300)",
                    "ATTACH 'other' AS x (TYPE postgres)",
                    "SET lock_configuration=false",
                ):
                    with pytest.raises(duckdb.Error):
                        conn.execute(sql)
                assert conn.execute("SELECT count(*) FROM duckdb_logs()").fetchone() == (0,)
                assert await admin.fetchval("SELECT count(*) FROM public.orders") == 2
            finally:
                conn.close()
            with pytest.raises(EngineUnavailable):
                open_locked_snapshot(spec, postgres_mount=prepared)

            # Actual one-use controller and cache close with the same typed
            # sealed source and verified scanner; no factory substitute.
            runtime = FederatedRuntime(tmp_path, extension)
            try:
                ctx = QueryContext(tenant, 1, uuid4())
                slot = runtime.claim(ctx)
                actual = await prepare_postgres(db, settings, tenant, source.id, 1, dataset)
                engine = slot.start(actual)
                assert actual.binding.columns
                query_rows = await engine.query(
                    ctx, rewritten.sql, rewritten.parameters, max_rows=20, timeout_s=5
                )
                assert query_rows.rows == ((1, "138****1111"),)
                assert actual._password._secret is None
                assert slot.cache is not None and slot.cache.live_memory_mib == 512
                with pytest.raises(EngineBusy):
                    runtime.claim(QueryContext(uuid4(), 1, uuid4()))
                slot.finish()
                assert await asyncio.to_thread(slot.cache.close, 5)
                assert slot.released
                second = QueryContext(tenant, 1, uuid4())
                slot = runtime.claim(second)
                actual = await prepare_postgres(db, settings, tenant, source.id, 1, dataset)
                engine = slot.start(actual)
                pending = asyncio.create_task(
                    engine.query(
                        second,
                        "SELECT sum(i) FROM range(100000000000) t(i)",
                        max_rows=1,
                        timeout_s=10,
                    )
                )
                assert slot.cache is not None
                async with asyncio.timeout(5):
                    while not slot.cache.live_leases:
                        await asyncio.sleep(0.01)
                assert not await engine.cancel(uuid4(), second.query_id)
                assert await engine.cancel(tenant, second.query_id)
                with pytest.raises(QueryCanceled):
                    await pending
                slot.finish()
                assert await asyncio.to_thread(slot.cache.close, 5)
            finally:
                assert await asyncio.to_thread(runtime.close, 5)

            # The real source guard uses the same test-only pinned source,
            # but a second actual readonly source connection and held lock.
            monkeypatch.setattr(postgres_guard, "pin_target", vars(postgres)["pin_target"])
            async with db.in_tenant(tenant) as tx:
                await tx.execute("UPDATE df.sources SET max_concurrency=2 WHERE id=$1", source.id)
                object_id = await tx.fetchval(
                    "SELECT id FROM df.source_objects WHERE discovery_id=$1 "
                    "AND object_name='orders'",
                    UUID(job.payload["discovery_id"]),
                )
            held = await prepare_guarded(db, settings, tenant, source.id, 1, dataset)
            assert SOURCE_SLOTS.active_weight(tenant, source.id) == 2
            guard = held.guard
            assert guard is not None and not guard.closed
            await verify_guarded_current(db, settings, held)
            async with db.in_tenant(tenant) as tx:
                await verify_prepared_tx(tx, settings, held)
            await admin.execute("SET lock_timeout='100ms'")
            with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
                await admin.execute("ALTER TABLE public.orders RENAME TO blocked")
            guarded = open_locked_snapshot(spec, postgres_mount=held)
            probe_waiter: asyncio.Task[postgres.ProbeResult] | None = None
            try:
                guarded_plan = rewrite(
                    "SELECT id,phone FROM orders.orders",
                    {"orders.orders": CatalogEntry(ds, guarded_relation(dataset))},
                    snapshot.principal,
                    snapshot.grants,
                    SYSTEM_CLOCK.now(),
                    max_rows=20,
                )
                assert guarded.execute(
                    guarded_plan.sql, dict(guarded_plan.parameters)
                ).fetchall() == [(1, "138****1111")]
                name = ".".join('"' + part + '"' for part in guarded_relation(dataset))
                assert guarded.execute(f"SELECT count(*) FROM {name}").fetchone() == (2,)  # noqa: S608
                # An ACCESS SHARE table lock does not block schema rename.
                # The new relation has same schema/name/columns, valid reader ACL,
                # and initially no rows; a guard that just filters wrong rows fails.
                await admin.execute("""
                    ALTER SCHEMA public RENAME TO original_public;
                    CREATE SCHEMA public;
                    CREATE TABLE public.orders (LIKE original_public.orders INCLUDING ALL)
                """)
                assert config.username.startswith("reader_") and config.username[7:].isalnum()
                await admin.execute(
                    f"GRANT USAGE ON SCHEMA public TO {config.username}; "
                    f"GRANT SELECT ON public.orders TO {config.username}"  # noqa: S608
                )
                try:
                    for sql in (
                        f"SELECT * FROM {name}",  # noqa: S608
                        f"SELECT count(*) FROM {name}",  # noqa: S608
                        f"SELECT id FROM {name} WHERE id=1",  # noqa: S608
                    ):
                        with pytest.raises(duckdb.Error, match="(?i)division by zero"):
                            guarded.execute(sql).fetchall()
                    await admin.execute("INSERT INTO public.orders VALUES (999,99,'forbidden')")
                    with pytest.raises(duckdb.Error, match="(?i)division by zero"):
                        guarded.execute(f"SELECT * FROM {name}").fetchall()  # noqa: S608
                    with pytest.raises(AttachUnavailable):
                        await verify_guarded_current(db, settings, held)
                finally:
                    await admin.execute(
                        "DROP SCHEMA public CASCADE; ALTER SCHEMA original_public RENAME TO public"
                    )
                await verify_guarded_current(db, settings, held)
                assert guarded.execute(f"SELECT count(*) FROM {name}").fetchone() == (2,)  # noqa: S608
                await admin.execute("CREATE TABLE public.ext_installations(id integer)")
                try:
                    with pytest.raises(duckdb.Error, match="(?i)division by zero"):
                        guarded.execute(f"SELECT count(*) FROM {name}").fetchall()  # noqa: S608
                    with pytest.raises(AttachUnavailable):
                        await verify_guarded_current(db, settings, held)
                finally:
                    await admin.execute("DROP TABLE public.ext_installations")
                # True exact row boundary and one extra row. Even LIMIT 1 or
                # an aggregate cannot return a silently truncated source scan.
                await admin.execute(
                    "INSERT INTO public.orders SELECT i,1,'x' FROM generate_series(3,100000) i"
                )
                assert guarded.execute(f"SELECT count(*) FROM {name}").fetchone() == (100000,)  # noqa: S608
                await admin.execute("INSERT INTO public.orders VALUES (100001,1,'x')")
                for sql in (f"SELECT count(*) FROM {name}", f"SELECT id FROM {name} LIMIT 1"):  # noqa: S608
                    with pytest.raises(duckdb.Error, match="df_source_resource_limit_"):
                        guarded.execute(sql).fetchall()
                await admin.execute("DELETE FROM public.orders WHERE id>=3")
                await admin.execute("UPDATE public.orders SET note=repeat('x',1048576) WHERE id=1")
                assert guarded.execute(f"SELECT count(*) FROM {name}").fetchone() == (2,)  # noqa: S608
                await admin.execute("UPDATE public.orders SET note=repeat('x',1048577) WHERE id=1")
                with pytest.raises(duckdb.Error, match="df_source_resource_limit_"):
                    guarded.execute(f"SELECT count(*) FROM {name}").fetchall()  # noqa: S608
                await admin.execute("UPDATE public.orders SET note='13800001111' WHERE id=1")
                # 63 uncompressed 1MiB values plus row overhead fit 64MiB;
                # a 64th value plus overhead exceeds the complete source bound.
                await admin.execute(
                    "INSERT INTO public.orders SELECT i,1,repeat('x',1048576) "
                    "FROM generate_series(3,65) i"
                )
                assert guarded.execute(f"SELECT count(*) FROM {name}").fetchone() == (65,)  # noqa: S608
                await admin.execute("INSERT INTO public.orders VALUES (66,1,repeat('x',1048576))")
                with pytest.raises(duckdb.Error, match="df_source_resource_limit_"):
                    guarded.execute(f"SELECT id FROM {name} LIMIT 1").fetchall()  # noqa: S608
                await admin.execute("DELETE FROM public.orders WHERE id>=3")
                await admin.execute("DELETE FROM public.orders")
                assert guarded.execute(f"SELECT count(*) FROM {name}").fetchone() == (0,)  # noqa: S608
                await admin.execute(
                    "INSERT INTO public.orders VALUES "
                    "(1,12.99,'13800001111'),(2,22.99,'13900002222')"
                )
                # A real registered-source probe must queue when its same
                # process source's two live connection slots are occupied by
                # this held source guard and verified native scanner.
                probe_waiter = asyncio.create_task(svc.test(p, source.id))
                await asyncio.sleep(0.1)
                assert not probe_waiter.done()
                assert SOURCE_SLOTS.active_weight(tenant, source.id) == 2
                connections = await admin.fetchval(
                    "SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE usename=$1",
                    config.username,
                )
                assert connections <= 2
            finally:
                guarded.close()
                await guard.close()
            assert guard.closed
            assert probe_waiter is not None and (await probe_waiter).ok
            assert SOURCE_SLOTS.active_weight(tenant, source.id) == 0
            await admin.execute(
                "ALTER TABLE public.orders RENAME TO released; "
                "ALTER TABLE public.released RENAME TO orders"
            )
            # Actual native engine cancellation must release native+source guard
            # together, not before real native shutdown.
            guarded_slot = FederatedRuntime(tmp_path, extension)
            try:
                ctx = QueryContext(tenant, 1, uuid4())
                slot = guarded_slot.claim(ctx)
                held = await prepare_guarded(db, settings, tenant, source.id, 1, dataset)
                assert held.guard is not None
                assert SOURCE_SLOTS.active_weight(tenant, source.id) == 2
                engine = slot.start(held)
                pending = asyncio.create_task(
                    engine.query(
                        ctx,
                        "SELECT sum(i) FROM range(100000000000) t(i)",
                        max_rows=1,
                        timeout_s=10,
                    )
                )
                assert slot.cache is not None
                async with asyncio.timeout(5):
                    while not slot.cache.live_leases:
                        await asyncio.sleep(0.01)
                with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
                    await admin.execute("ALTER TABLE public.orders RENAME TO blocked")
                sample_waiter = asyncio.create_task(
                    sample_object(
                        db, settings, SampleAdmission(), p, source.id, object_id, uuid4(), 1
                    )
                )
                await asyncio.sleep(0.1)
                assert not sample_waiter.done()
                assert SOURCE_SLOTS.active_weight(tenant, source.id) == 2
                assert await engine.cancel(tenant, ctx.query_id)
                with pytest.raises(QueryCanceled):
                    await pending
                assert await slot.finish_async()
                assert held.guard.closed and slot.released
                assert (await sample_waiter).rows
                assert SOURCE_SLOTS.active_weight(tenant, source.id) == 0
                await admin.execute(
                    "ALTER TABLE public.orders RENAME TO released; "
                    "ALTER TABLE public.released RENAME TO orders"
                )
            finally:
                assert await asyncio.to_thread(guarded_slot.close, 5)

            async with db.in_tenant(tenant) as tx:
                await tx.execute("UPDATE df.sources SET max_concurrency=4 WHERE id=$1", source.id)

            # Original ASGI route + actual metadata-only registry + guarded
            # native query; no fake session, engine or source response.
            actual_settings = Settings(
                settings.role,
                {**settings.values, "DF_DATA_DIR": str(tmp_path), "DF_ENGINE_MEMORY_BUDGET": 1536},
            )
            other = await new_tenant(db)
            outsider = await new_member(db, other, identity="owner")
            (tmp_path / "files" / str(other)).mkdir(parents=True)
            async with db.in_tenant(other) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            assembly = create_query_assembly(
                actual_settings,
                db,
                extension,
                container_limit_mib=2048,
                reserve_api_projection=True,
                reserve_federated=True,
            )
            assert assembly.runtime.federated is not None
            assert assembly.runtime.cache.limits.memory_budget_mib == 512
            try:
                app = create_app(
                    actual_settings, db, StaticReadiness(), query_service=assembly.service
                )

                def headers(token: str) -> dict[str, str]:
                    return {
                        "cookie": f"__Host-df_session={token}; __Host-df_csrf=synthetic",
                        "x-csrf-token": "synthetic",
                    }

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="https://df.test"
                ) as client:

                    async def query(
                        token: str,
                        sql: str = "SELECT id,phone FROM orders.orders",
                        qid: UUID | None = None,
                        timeout_seconds: int | None = None,
                    ) -> httpx.Response:
                        return await client.post(
                            "/api/v1/queries",
                            headers=headers(token),
                            json={
                                "sql": sql,
                                "context": "console",
                                "query_id": str(qid or uuid4()),
                                "limits": {"timeout_seconds": timeout_seconds}
                                if timeout_seconds is not None
                                else {},
                            },
                        )

                    qid = uuid4()
                    actual_prepare = pg_execution.prepare_guarded
                    effective: list[int | None] = []

                    async def observe_timeout(*args: object, **kwargs: object) -> PreparedPostgres:
                        receipt = await actual_prepare(*args, **kwargs)
                        effective.append(receipt.effective_timeout_ms)
                        return receipt

                    monkeypatch.setattr(pg_execution, "prepare_guarded", observe_timeout)
                    try:
                        positive = await query(peer.token, qid=qid, timeout_seconds=2)
                        assert positive.status_code == 200, positive.text
                        assert effective == [2000]
                        # Factory and fixed source statement both verify actual
                        # PG pg_settings.statement_timeout == effective+5000.
                        async with db.in_tenant(tenant) as tx:
                            await tx.execute(
                                "UPDATE df.sources SET query_timeout_seconds=3 WHERE id=$1",
                                source.id,
                            )
                        try:
                            lower_source = await query(peer.token, timeout_seconds=5)
                            assert lower_source.status_code == 200, lower_source.text
                            assert effective == [2000, 3000]
                        finally:
                            async with db.in_tenant(tenant) as tx:
                                await tx.execute(
                                    "UPDATE df.sources SET query_timeout_seconds=30 WHERE id=$1",
                                    source.id,
                                )
                    finally:
                        monkeypatch.setattr(pg_execution, "prepare_guarded", actual_prepare)
                    assert positive.json()["rows"] == [[1, "138****1111"]]
                    assert [c["masked"] for c in positive.json()["columns"]] == [False, True]
                    hidden = await query(peer.token, "SELECT cost FROM orders.orders")
                    assert hidden.status_code == 400, hidden.text
                    assert hidden.json()["error"]["code"] == "column_not_found"
                    await admin.execute(
                        "UPDATE public.orders SET note=repeat('x',1048577) WHERE id=1"
                    )
                    try:
                        oversized = await query(peer.token)
                        assert oversized.status_code == 422, oversized.text
                        assert oversized.json()["error"]["code"] == "query_resource_exceeded"
                    finally:
                        await admin.execute(
                            "UPDATE public.orders SET note='13800001111' WHERE id=1"
                        )
                    assert (await query(outsider.token)).status_code == 404
                    assert (
                        await query(
                            peer.token, "SELECT * FROM postgres_query('src_orders','SELECT 1')"
                        )
                    ).status_code in {400, 422, 403, 404}
                    async with db.in_tenant(tenant) as tx:
                        audit = await tx.fetchrow(
                            "SELECT status,rows_returned,sql_text FROM df.access_log "
                            "WHERE query_id=$1",
                            qid,
                        )
                        assert audit and audit["status"] == "ok" and audit["rows_returned"] == 1
                        assert "13800001111" not in audit["sql_text"]
                    # Actual source lock waiter cancellation, before native
                    # execution, preserves source and tenant/session isolation.
                    tr = admin.transaction()
                    await tr.start()
                    await admin.execute("LOCK TABLE public.orders IN ACCESS EXCLUSIVE MODE")
                    qid = uuid4()
                    pending = asyncio.create_task(query(peer.token, qid=qid))
                    try:
                        async with asyncio.timeout(5):
                            while not await admin.fetchval(
                                "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_locks "
                                "WHERE relation='public.orders'::regclass AND NOT granted)"
                            ):
                                await asyncio.sleep(0.02)
                        wrong = await client.post(
                            f"/api/v1/queries/{qid}/cancel", headers=headers(owner.token)
                        )
                        assert wrong.status_code == 404, wrong.text
                        canceled = await client.post(
                            f"/api/v1/queries/{qid}/cancel", headers=headers(peer.token)
                        )
                        assert canceled.status_code == 204, canceled.text
                        outcome = await pending
                        assert outcome.status_code == 409, outcome.text
                    finally:
                        await tr.rollback()
                        if not pending.done():
                            pending.cancel()
                            await asyncio.gather(pending, return_exceptions=True)
                    async with db.in_tenant(tenant) as tx:
                        audit = await tx.fetchrow(
                            "SELECT status,error_code,rows_returned FROM df.access_log "
                            "WHERE query_id=$1",
                            qid,
                        )
                        assert audit and tuple(audit.values()) == ("cancelled", "query_canceled", 0)
                    # Actual route cancel after the dedicated native cursor
                    # exists (not a queued/preflight or frontend fake cancel).
                    await admin.execute(
                        "INSERT INTO public.orders SELECT i,1,'x' FROM generate_series(3,20000) i"
                    )
                    qid = uuid4()
                    pending = asyncio.create_task(
                        query(
                            owner.token,
                            "SELECT sum(a.id*b.id) FROM orders.orders a CROSS JOIN orders.orders b",
                            qid,
                        )
                    )
                    try:
                        async with asyncio.timeout(8):
                            while True:
                                if pending.done():
                                    raise AssertionError((await pending).text)
                                slot = assembly.runtime.federated._slot
                                if (
                                    slot is not None
                                    and slot.ctx.query_id == qid
                                    and slot.cache is not None
                                    and slot.cache.live_leases
                                ):
                                    break
                                await asyncio.sleep(0.005)
                        wrong = await client.post(
                            f"/api/v1/queries/{qid}/cancel", headers=headers(peer.token)
                        )
                        assert wrong.status_code == 404, wrong.text
                        canceled = await client.post(
                            f"/api/v1/queries/{qid}/cancel", headers=headers(owner.token)
                        )
                        assert canceled.status_code == 204, canceled.text
                        outcome = await pending
                        assert outcome.status_code == 409, outcome.text
                        async with db.in_tenant(tenant) as tx:
                            audit = await tx.fetchrow(
                                "SELECT status,error_code,rows_returned FROM df.access_log "
                                "WHERE query_id=$1",
                                qid,
                            )
                            assert audit and tuple(audit.values()) == (
                                "cancelled",
                                "query_canceled",
                                0,
                            )
                    finally:
                        if not pending.done():
                            pending.cancel()
                            await asyncio.gather(pending, return_exceptions=True)
                        await admin.execute("DELETE FROM public.orders WHERE id>=3")
                    # Deliberate true source-generation change after actual
                    # native read but before final reauthorization/commit.
                    original_verify = pg_execution.verify_guarded_current

                    async def change_after_read(
                        db_arg: Database, settings_arg: Settings, receipt: PreparedPostgres
                    ) -> None:
                        await original_verify(db_arg, settings_arg, receipt)
                        async with db.in_tenant(tenant) as tx:
                            await tx.execute(
                                "UPDATE df.sources SET config_version=2 WHERE id=$1", source.id
                            )

                    monkeypatch.setattr(pg_execution, "verify_guarded_current", change_after_read)
                    try:
                        qid = uuid4()
                        stale = await query(peer.token, qid=qid)
                        assert stale.status_code != 200 and "138****1111" not in stale.text
                        async with db.in_tenant(tenant) as tx:
                            audit = await tx.fetchrow(
                                "SELECT status,rows_returned FROM df.access_log WHERE query_id=$1",
                                qid,
                            )
                            assert audit and audit["status"] != "ok" and audit["rows_returned"] == 0
                    finally:
                        monkeypatch.setattr(pg_execution, "verify_guarded_current", original_verify)
                        async with db.in_tenant(tenant) as tx:
                            await tx.execute(
                                "UPDATE df.sources SET config_version=1 WHERE id=$1", source.id
                            )
                    await migrated_db.owner_fetch("REVOKE INSERT ON df.access_log FROM df_app")
                    try:
                        audit_failed = await query(peer.token)
                        assert audit_failed.status_code == 503, audit_failed.text
                        assert audit_failed.json()["error"]["code"] == "audit_unavailable"
                        assert "138****1111" not in audit_failed.text
                    finally:
                        await migrated_db.owner_fetch("GRANT INSERT ON df.access_log TO df_app")
                    assert (await query(peer.token)).status_code == 200
            finally:
                assert await asyncio.to_thread(assembly.close)

            # Legacy or stale physical bindings cannot silently remount the
            # same-shaped source under old dataset grants.
            physical = {
                "schema": "public",
                "table": "orders",
                "config_version": 1,
                "discovery_id": job.payload["discovery_id"],
                "native_identity": identity,
            }
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                    dataset,
                    json.dumps({"schema": "public", "table": "orders"}),
                )
            with pytest.raises(AttachUnavailable):
                await prepare_postgres(db, settings, tenant, source.id, 1, dataset)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                    dataset,
                    json.dumps(dict(physical, config_version=2)),
                )
            with pytest.raises(AttachUnavailable):
                await prepare_postgres(db, settings, tenant, source.id, 1, dataset)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                    dataset,
                    json.dumps(physical),
                )

            # Same-shaped physical relation replacement between preflight and
            # native attach is detected by actual PostgreSQL relation OID.
            before_replace = await prepare_postgres(db, settings, tenant, source.id, 1, dataset)
            await admin.execute("""
                ALTER TABLE public.orders RENAME TO old_orders;
                CREATE TABLE public.orders (LIKE public.old_orders INCLUDING ALL);
                INSERT INTO public.orders SELECT * FROM public.old_orders
            """)
            assert config.username.startswith("reader_") and config.username[7:].isalnum()
            await admin.execute(f"GRANT SELECT ON public.orders TO {config.username}")  # noqa: S608
            with pytest.raises(EngineUnavailable):
                open_locked_snapshot(spec, postgres_mount=before_replace)
            await admin.execute(
                "DROP TABLE public.orders; ALTER TABLE public.old_orders RENAME TO orders"
            )

            # Identity can change at the pinned backend after preflight. A
            # real internal marker introduced before native attach must prevent
            # a usable factory instance even with otherwise identical config.
            before_marker = await prepare_postgres(db, settings, tenant, source.id, 1, dataset)
            await admin.execute("CREATE TABLE public.ext_installations(id integer)")
            with pytest.raises(EngineUnavailable):
                open_locked_snapshot(spec, postgres_mount=before_marker)
            assert before_marker._password._secret is None
            with pytest.raises(AttachUnavailable):
                await prepare_postgres(db, settings, tenant, source.id, 1, dataset)
            await admin.execute("DROP TABLE public.ext_installations")
            stale = await prepare_postgres(db, settings, tenant, source.id, 1, dataset)
            async with db.in_tenant(tenant) as tx:
                await tx.execute("UPDATE df.sources SET config_version=2 WHERE id=$1", source.id)
            with pytest.raises(AttachUnavailable):
                await verify_prepared_current(db, settings, stale)
            assert stale._password._secret is None
        finally:
            await admin.close()

    run(with_db(migrated_db, body))
