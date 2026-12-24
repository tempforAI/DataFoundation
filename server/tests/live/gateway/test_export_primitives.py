"""Real PG token CAS/RLS plus native filesystem export artifact checks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from datafoundation.gateway.exports.files import write_csv
from datafoundation.gateway.exports.repository import (
    ExportNotFound,
    consume_download,
    issue_download,
)
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session, session_token_hash
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("15:V-27")
def test_real_export_token_one_use_and_session_binding(migrated_db: MetaDb, tmp_path: Path) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        other = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        outsider = await new_member(db, other, identity="owner")
        neighbor = await new_member(db, tenant, identity="owner")
        p = await resolve_session(db, owner.token)
        p_out = await resolve_session(db, outsider.token)
        p_neighbor = await resolve_session(db, neighbor.token)
        other_token = secrets.token_urlsafe(32)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.web_sessions
                    (tenant_id,user_id,token_hash,idle_expires_at,absolute_expires_at)
                    VALUES($1,$2,$3,clock_timestamp()+interval '30 minutes',
                    clock_timestamp()+interval '1 hour')""",
                tenant,
                p.user_id,
                session_token_hash(other_token),
            )
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            snapshot = await load_snapshot_tx(tx, tenant, p.user_id, "sql")
        other_session = await resolve_session(db, other_token)
        artifact = write_csv(tmp_path, tenant, ["id", "text"], [(1, "=cmd")])
        spec = json.dumps(
            {
                "sql": "SELECT 1",
                "session_id": str(p.session_id),
                "policy_version": snapshot.principal.policy_version,
                "authz_version": snapshot.principal.authz_version,
            }
        )

        async def add_ready() -> UUID:
            eid = uuid4()
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.exports(id,tenant_id,requested_by,kind,format,
                        spec,status,row_count,byte_size,file_path,file_sha256,finished_at)
                    VALUES($1,$2,$3,'query','csv',$4::jsonb,'succeeded',$5,$6,$7,$8,clock_timestamp())""",
                    eid,
                    tenant,
                    p.user_id,
                    spec,
                    artifact.rows,
                    artifact.bytes,
                    artifact.relative,
                    artifact.sha256,
                )
            return eid

        eid = await add_ready()
        first = await issue_download(db, tmp_path, p, eid)
        latest = await issue_download(db, tmp_path, p, eid)
        assert first.token != latest.token and latest.token not in repr(latest)
        async with db.in_tenant(tenant) as tx:
            digest = await tx.fetchval(
                "SELECT download_token_hash FROM df.exports WHERE id=$1", eid
            )
            assert digest == hashlib.sha256(latest.token.encode()).digest()
        for wrong in (p_out, p_neighbor, other_session):
            with pytest.raises(ExportNotFound):
                await issue_download(db, tmp_path, wrong, eid)
            with pytest.raises(ExportNotFound):
                await consume_download(db, tmp_path, wrong, eid, latest.token)
        with pytest.raises(ExportNotFound):
            await consume_download(db, tmp_path, p, eid, first.token)

        async def attempt() -> int:
            try:
                with await consume_download(db, tmp_path, p, eid, latest.token) as stream:
                    assert b"'=cmd" in stream.read()
                return 1
            except ExportNotFound:
                return 0

        assert sum(await asyncio.gather(attempt(), attempt())) == 1
        with pytest.raises(ExportNotFound):
            await issue_download(db, tmp_path, p, eid)
        expired = await add_ready()
        link = await issue_download(db, tmp_path, p, expired)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.exports SET download_expires_at=clock_timestamp()-interval '1 second' "
                "WHERE id=$1",
                expired,
            )
        with pytest.raises(ExportNotFound):
            await consume_download(db, tmp_path, p, expired, link.token)
        stale = await add_ready()
        stale_link = await issue_download(db, tmp_path, p, stale)
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        with pytest.raises(ExportNotFound):
            await consume_download(db, tmp_path, p, stale, stale_link.token)

    run(with_db(migrated_db, body))


@pytest.mark.security
@pytest.mark.req("07:D-31")
def test_real_export_distinct_grant_and_policy_reauthorization(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    from datafoundation.engine.async_query import AsyncSnapshotEngine
    from datafoundation.engine.cache import CacheLimits, InstanceCache
    from datafoundation.engine.runtime import ServerSnapshotRuntime
    from datafoundation.gateway.exports.repository import authorize_query_export
    from datafoundation.gateway.registry import MountedDataset, TrustedCatalogRegistry
    from datafoundation.gateway.rewrite import CatalogEntry, GatewayError
    from datafoundation.gateway.service import QueryService

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        member = await new_member(db, tenant)
        dataset, column, grant = uuid4(), uuid4(), uuid4()
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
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
            await tx.execute(
                """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                    logical_type,engine_type,sensitivity)
                VALUES($1,$2,$3,1,'id','integer','INTEGER','public')""",
                column,
                tenant,
                dataset,
            )
            await tx.execute(
                """INSERT INTO df.grants(id,tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions) VALUES($1,$2,'member',$3,'dataset',$4,
                    ARRAY['discover','query'])""",
                grant,
                tenant,
                str(member.user_id),
                str(dataset),
            )
            snap = await load_snapshot_tx(tx, tenant, member.user_id, "sql")
            ds = next(d for d in snap.datasets if d.id == dataset)
            stamp = await tx.fetchval("SELECT updated_at FROM df.datasets WHERE id=$1", dataset)
        p = await resolve_session(db, member.token)
        ext = tmp_path / "extensions"
        ext.mkdir()
        (tmp_path / "files" / str(tenant)).mkdir(parents=True)
        cache = InstanceCache(CacheLimits(512))
        runtime = ServerSnapshotRuntime(tmp_path, ext, cache, AsyncSnapshotEngine(cache))
        registry = TrustedCatalogRegistry(runtime)
        registry.publish(
            tenant,
            1,
            {"raw.orders": MountedDataset(CatalogEntry(ds, ("memory", "main", "orders")), stamp)},
        )
        service = QueryService(db, registry)
        try:
            async with db.in_tenant(tenant) as tx:
                with pytest.raises(GatewayError, match="dataset_export_forbidden"):
                    await authorize_query_export(service, tx, p, "SELECT id FROM raw.orders")
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.grants SET actions=ARRAY['discover','query','export'] WHERE id=$1",
                    grant,
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            async with db.in_tenant(tenant) as tx:
                admission = await authorize_query_export(
                    service, tx, p, "SELECT id FROM raw.orders"
                )
                assert admission.plan.max_rows == 1_000_000
                assert admission.plan.datasets == ("raw.orders",)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.grants SET actions=ARRAY['discover','query'] WHERE id=$1", grant
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            async with db.in_tenant(tenant) as tx:
                with pytest.raises(GatewayError, match="dataset_export_forbidden"):
                    await authorize_query_export(service, tx, p, "SELECT id FROM raw.orders")
            assert not cache.live_leases
        finally:
            assert runtime.close()

    run(with_db(migrated_db, body))
