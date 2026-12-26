"""Real PG RLS/policy/audit and actual locked DuckDB execution/HTTP integration."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.api.queries import router
from datafoundation.config import Role, load_settings
from datafoundation.engine.async_query import AsyncSnapshotEngine
from datafoundation.engine.cache import CacheLimits, InstanceCache
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway.registry import MountedDataset, TrustedCatalogRegistry
from datafoundation.gateway.rewrite import CatalogEntry, GatewayError
from datafoundation.gateway.service import QueryLimits, QueryService
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_real_policy_audit_route_limit_and_isolation(migrated_db: MetaDb, tmp_path: Path) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        other = await new_tenant(db)
        member = await new_member(db, tenant)
        outsider = await new_member(db, other, identity="owner")
        same_tenant_other = await new_member(db, tenant)
        dataset = uuid4()
        columns = [uuid4() for _ in range(4)]
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.feature_grants SET features=ARRAY['df.catalog.view','df.sql.use'] "
                "WHERE role_key='member'"
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                VALUES($1,$2,'raw','orders','lake','file_snapshot','upload',$3)""",
                dataset,
                tenant,
                member.user_id,
            )
            for i, (name, logical, engine_type, sensitivity) in enumerate(
                (
                    ("id", "integer", "INTEGER", "public"),
                    ("region", "string", "VARCHAR", "internal"),
                    ("phone", "string", "VARCHAR", "masked"),
                    ("secret", "string", "VARCHAR", "secret"),
                ),
                1,
            ):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                        logical_type,engine_type,sensitivity)
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8)""",
                    columns[i - 1],
                    tenant,
                    dataset,
                    i,
                    name,
                    logical,
                    engine_type,
                    sensitivity,
                )
            await tx.execute(
                "UPDATE df.dataset_columns SET mask_fn='mask_phone' WHERE id=$1", columns[2]
            )
            await tx.execute(
                """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions,row_filter)
                VALUES($1,'member',$2,'dataset',$3,ARRAY['discover','query'],$4::jsonb)""",
                tenant,
                str(member.user_id),
                str(dataset),
                json.dumps({"col": str(columns[1]), "op": "eq", "value": "east"}),
            )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            snap = await load_snapshot_tx(tx, tenant, member.user_id, "sql")
            ds = next(d for d in snap.datasets if d.id == dataset)
            stamp = await tx.fetchval("SELECT updated_at FROM df.datasets WHERE id=$1", dataset)
        p = await resolve_session(db, member.token)
        p_out = await resolve_session(db, outsider.token)
        p_other = await resolve_session(db, same_tenant_other.token)
        ext = tmp_path / "extensions"
        ext.mkdir()
        for tid in (tenant, other):
            (tmp_path / "files" / str(tid)).mkdir(parents=True)
        cache = InstanceCache(CacheLimits(1024))
        engine = AsyncSnapshotEngine(cache)
        runtime = ServerSnapshotRuntime(tmp_path, ext, cache, engine)
        try:
            registry = TrustedCatalogRegistry(runtime)
            registry.publish(
                tenant,
                1,
                {
                    "raw.orders": MountedDataset(
                        CatalogEntry(ds, ("memory", "main", "orders_fixture")), stamp
                    )
                },
            )
            registry.publish(other, 1, {})
            # Only the trusted fixture mount layer populates these synthetic relations.
            with cache.acquire(tenant, 1) as lease:
                lease.cursor.execute("""CREATE TABLE orders_fixture(id INTEGER,region VARCHAR,
                    phone VARCHAR,secret VARCHAR);
                    INSERT INTO orders_fixture VALUES(1,'east','13800001111','private-a'),
                    (2,'west','13900001111','private-b'),(3,'east',NULL,'private-c')""")
            with cache.acquire(other, 1) as lease:
                lease.cursor.execute(
                    "CREATE TABLE orders_fixture(id INTEGER);INSERT INTO orders_fixture VALUES(999)"
                )
            service = QueryService(db, registry)
            result = await service.execute(
                p, "SELECT id,phone FROM raw.orders ORDER BY id", uuid4()
            )
            assert result.rows == ((1, "138****1111"), (3, None))
            assert result.row_count == 2 and not result.truncated
            truncated = await service.execute(
                p, "SELECT id FROM raw.orders ORDER BY id", uuid4(), limits=QueryLimits(1)
            )
            assert truncated.rows == ((1,),) and truncated.truncated_by == "rows"
            for principal, sql, code in (
                (p, "SELECT secret FROM raw.orders", "column_not_found"),
                (p, "SELECT * FROM read_csv('/etc/hosts')", "function_not_allowed"),
                (p_other, "SELECT * FROM raw.orders", "dataset_not_found"),
                (p_out, "SELECT * FROM raw.orders", "dataset_not_found"),
            ):
                with pytest.raises(GatewayError, match=code):
                    await service.execute(principal, sql, uuid4())
            settings = load_settings(base_env(), Role.SERVER)
            app = create_app(settings, db, StaticReadiness(), routers=(router,))
            app.state.query_service = service
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.example.test"
            ) as client:
                headers = {
                    "cookie": f"__Host-df_session={member.token}; __Host-df_csrf=synthetic",
                    "x-csrf-token": "synthetic",
                }
                response = await client.post(
                    "/api/v1/queries",
                    headers=headers,
                    json={"sql": "SELECT id FROM raw.orders ORDER BY id", "context": "console"},
                )
                assert response.status_code == 200 and response.json()["rows"] == [[1], [3]]
                denied = await client.post(
                    "/api/v1/queries",
                    headers=headers,
                    json={"sql": "SELECT secret FROM raw.orders", "context": "console"},
                )
                assert (
                    denied.status_code == 400
                    and denied.json()["error"]["code"] == "column_not_found"
                )

                sample = await client.post(
                    "/api/v1/queries",
                    headers=headers,
                    json={"sql": "SELECT id FROM raw.orders", "context": "dataset_sample"},
                )
                assert sample.status_code == 200 and sample.json()["row_count"] == 2
                blocked_preview = await client.post(
                    "/api/v1/queries",
                    headers=headers,
                    json={"sql": "SELECT count(*) FROM raw.orders", "context": "dataset_sample"},
                )
                assert blocked_preview.status_code == 403
                history = await client.get("/api/v1/queries/history", headers=headers)
                assert history.status_code == 200 and history.json()["total"] >= 6
                cancellation = await client.post(
                    f"/api/v1/queries/{uuid4()}/cancel", headers=headers
                )
                assert cancellation.status_code == 404
            async with db.in_tenant(tenant) as tx:
                audit = await tx.fetch(
                    "SELECT status,error_code,rewritten_hash,rows_returned,sql_text,"
                    "row_filters::text FROM df.access_log ORDER BY seq"
                )
                assert any(
                    r["status"] == "ok"
                    and r["rows_returned"] == 2
                    and len(r["rewritten_hash"]) == 64
                    for r in audit
                )
                assert any(
                    r["status"] == "denied" and r["error_code"] == "dataset_not_found"
                    for r in audit
                )
                assert any(
                    r["status"] == "rejected" and r["error_code"] == "column_not_found"
                    for r in audit
                )
                assert all("private-a" not in str(r) and "13800001111" not in str(r) for r in audit)
                assert all("east" not in r["row_filters"] for r in audit)
            # Same-turn stored logical SQL is reauthorized, never stored result rows.
            turn = uuid4()
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """WITH n AS (SELECT clock_timestamp() AS t)
                    INSERT INTO df.agent_results(tenant_id,user_id,turn_id,code,tool,
                      logical_sql,columns,created_at,expires_at)
                    SELECT $1,$2,$3,'r1','sql_query',$4,'[]'::jsonb,t,
                      t+interval '30 minutes' FROM n""",
                    tenant,
                    member.user_id,
                    turn,
                    "SELECT id FROM raw.orders",
                )
            ref = await service.execute(
                p, "SELECT id FROM result.r1 ORDER BY id", uuid4(), channel="agent", turn_id=turn
            )
            assert ref.rows == ((1,), (3,))
            with pytest.raises(GatewayError, match="dataset_not_found"):
                await service.execute(
                    p, "SELECT id FROM result.r1", uuid4(), channel="agent", turn_id=uuid4()
                )
            with pytest.raises(GatewayError, match="dataset_not_found"):
                await service.execute(
                    p, "SELECT id FROM result.r1", uuid4(), channel="sql", turn_id=turn
                )
            # Actual cancellation: large but syntactically admitted cross-product, no business data.
            qid = uuid4()
            task = asyncio.create_task(
                service.execute(
                    p,
                    "SELECT sum(a.n+b.n) FROM range(100000) a(n) CROSS JOIN range(100000) b(n)",
                    uuid4(),
                    query_id=qid,
                )
            )
            for _ in range(200):
                if cache.live_leases:
                    break
                await asyncio.sleep(0.01)
            assert cache.live_leases
            assert not await service.cancel(p_other, qid)
            assert not await service.cancel(p_out, qid)
            assert await service.cancel(p, qid)
            with pytest.raises(GatewayError, match="query_canceled"):
                await task
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT status FROM df.access_log WHERE query_id=$1",
                        qid,
                    )
                    == "cancelled"
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.access_log WHERE result_refs @> $1::jsonb",
                        json.dumps(["r1"]),
                    )
                    == 1
                )
            # Real audit INSERT failure in this throwaway database, not an injected fake.
            await migrated_db.owner_fetch("REVOKE INSERT ON df.access_log FROM df_app")
            try:
                with pytest.raises(GatewayError, match="audit_unavailable"):
                    await service.execute(p, "SELECT id FROM raw.orders", uuid4())
            finally:
                await migrated_db.owner_fetch("GRANT INSERT ON df.access_log TO df_app")
            # Logout during a real native query does not advance the policy version.
            # Interpose at the completed engine-call boundary, then revoke the real session.
            original_query = engine.query

            async def revoke_after_query(*args: object, **kwargs: object) -> object:
                result = await original_query(*args, **kwargs)  # type: ignore[arg-type]
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.web_sessions SET ended_at=clock_timestamp(), "
                        "end_reason='logout' WHERE id=$1",
                        p.session_id,
                    )
                return result

            engine.query = revoke_after_query  # type: ignore[method-assign,assignment]
            qid = uuid4()
            with pytest.raises(GatewayError, match="unauthorized"):
                await service.execute(p, "SELECT id FROM raw.orders", uuid4(), query_id=qid)
            async with db.in_tenant(tenant) as tx:
                revoked_audit = await tx.fetchrow(
                    "SELECT status,error_code,rows_returned,bytes_returned FROM df.access_log "
                    "WHERE query_id=$1",
                    qid,
                )
                assert revoked_audit is not None and revoked_audit["error_code"] == "unauthorized"
                assert revoked_audit["rows_returned"] == 0 and revoked_audit["bytes_returned"] == 0
        finally:
            runtime.close()

    run(with_db(migrated_db, body))
