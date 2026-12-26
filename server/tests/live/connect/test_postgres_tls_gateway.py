"""Actual production-mode verify-full PG gateway on an isolated TLS PG16.2."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import os
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, Settings, load_settings
from datafoundation.connect import postgres, postgres_attach, postgres_guard, postgres_tls, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.gateway.assembly import create_query_assembly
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
def test_actual_verify_full_gateway_private_system_ca_and_native_cancel(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    live_dsn: Callable[[str], str],
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    original, password, policy, _, _ = target
    ca_path = os.environ.get("DF_TEST_TLS_CA")
    wrong_path = os.environ.get("DF_TEST_TLS_WRONG_CA")
    if not ca_path or not wrong_path:
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("synthetic TLS CA fixture missing from L2 gate")
        pytest.skip("synthetic TLS CA fixture required")
    monkeypatch.setenv("SSL_CERT_FILE", ca_path)
    ca = Path(ca_path).read_text()
    wrong = Path(wrong_path).read_text()
    config = original.model_copy(
        update={"host": "df-source.test.invalid", "sslmode": "verify-full", "sslrootcert_pem": ca}
    )
    wrong_pin = False

    async def synthetic_pin(_policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
        assert port == config.port and host in {config.host, "wrong.test.invalid"}
        return PinnedTarget(
            host, ipaddress.ip_address("127.0.0.2" if wrong_pin else "127.0.0.1"), port
        )

    for module in (postgres, service, postgres_attach, postgres_guard):
        monkeypatch.setattr(module, "pin_target", synthetic_pin)
    assert postgres_tls.federated_tls_supported(config)
    assert not postgres_tls.federated_tls_supported(original)
    settings = load_settings(
        base_env(DF_MASTER_KEY=base64.b64encode(bytes(range(32))).decode()), Role.SERVER
    )
    extension = Path(os.environ["DF_TEST_ENGINE_EXT_DIR"])

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        peer = await new_member(db, tenant)
        viewer = await new_member(db, tenant)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            await tx.execute(
                "UPDATE df.feature_grants SET features=ARRAY['df.sql.use','df.catalog.view'] "
                "WHERE role_key='member'"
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
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions) VALUES($1,'member',$2,'dataset',$3,ARRAY['discover'])""",
                    tenant,
                    str(viewer.user_id),
                    str(dataset),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                await load_snapshot_tx(tx, tenant, peer.user_id, "sql")
            (tmp_path / "files" / str(tenant)).mkdir(parents=True)
            actual_settings = Settings(
                settings.role,
                {**settings.values, "DF_DATA_DIR": str(tmp_path), "DF_ENGINE_MEMORY_BUDGET": 1536},
            )
            assembly = create_query_assembly(
                actual_settings,
                db,
                extension,
                container_limit_mib=2048,
                reserve_api_projection=True,
                reserve_federated=True,
            )
            assert assembly.runtime.federated is not None
            paths: list[Path] = []
            actual_ca = postgres_guard.SourceGuard.configure_ca

            def remember(guard: postgres_guard.SourceGuard, pem: str | None) -> None:
                actual_ca(guard, pem)
                if guard._ca_dir is not None:
                    path = guard._ca_dir / "root.pem"
                    assert (
                        path.stat().st_mode & 0o777 == 0o600
                        and guard._ca_dir.stat().st_mode & 0o777 == 0o700
                    )
                    paths.append(path)

            monkeypatch.setattr(postgres_guard.SourceGuard, "configure_ca", remember)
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
                        token: str = peer.token,
                        sql: str = "SELECT id,phone FROM orders.orders",
                        qid: UUID | None = None,
                    ) -> httpx.Response:
                        return await client.post(
                            "/api/v1/queries",
                            headers=headers(token),
                            json={
                                "sql": sql,
                                "context": "console",
                                "query_id": str(qid or uuid4()),
                            },
                        )

                    async def tree_value(
                        token: str, client_arg: httpx.AsyncClient = client
                    ) -> bool:
                        tree = await client_arg.get("/api/v1/catalog/tree", headers=headers(token))
                        assert tree.status_code == 200, tree.text
                        entries = [
                            item
                            for space in tree.json()["spaces"]
                            for item in space["datasets"]
                            if item["id"] == str(dataset)
                        ]
                        assert len(entries) == 1, tree.text
                        value = entries[0]["queryable"]
                        assert isinstance(value, bool)
                        return value

                    assert await tree_value(owner.token) is True
                    assert await tree_value(peer.token) is True
                    assert await tree_value(viewer.token) is False
                    unmounted = create_app(actual_settings, db, StaticReadiness())
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=unmounted), base_url="https://df.test"
                    ) as no_engine:
                        assert await tree_value(owner.token, no_engine) is False
                    async with db.in_tenant(tenant) as tx:
                        await tx.execute(
                            "UPDATE df.sources SET config_version=2 WHERE id=$1", source.id
                        )
                    assert await tree_value(owner.token) is False
                    async with db.in_tenant(tenant) as tx:
                        await tx.execute(
                            "UPDATE df.sources SET config_version=1 WHERE id=$1", source.id
                        )
                        original_physical = await tx.fetchval(
                            "SELECT physical::text FROM df.datasets WHERE id=$1", dataset
                        )
                        bad_physical = json.loads(original_physical)
                        bad_physical["native_identity"]["relation_oid"] += 1
                        await tx.execute(
                            "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                            dataset,
                            json.dumps(bad_physical),
                        )
                    assert await tree_value(owner.token) is False
                    async with db.in_tenant(tenant) as tx:
                        await tx.execute(
                            "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                            dataset,
                            original_physical,
                        )
                    assert await tree_value(owner.token) is True
                    positive = await query()
                    assert positive.status_code == 200, positive.text
                    assert positive.json()["rows"] == [[1, "138****1111"]]
                    assert paths and all(not p.exists() for p in paths)
                    # System trust positive uses synthetic CA only in this subprocess.
                    async with db.in_tenant(tenant) as tx:
                        await tx.execute(
                            "UPDATE df.sources SET config=$2::jsonb WHERE id=$1",
                            source.id,
                            config.model_copy(update={"sslrootcert_pem": None}).model_dump_json(),
                        )
                    system = await query()
                    assert system.status_code == 200, system.text
                    for bad in (
                        config.model_copy(update={"sslrootcert_pem": wrong}),
                        config.model_copy(update={"host": "wrong.test.invalid"}),
                        original,
                    ):
                        async with db.in_tenant(tenant) as tx:
                            await tx.execute(
                                "UPDATE df.sources SET config=$2::jsonb WHERE id=$1",
                                source.id,
                                bad.model_dump_json(),
                            )
                        refused = await query()
                        assert refused.status_code != 200 and "138****1111" not in refused.text
                        if bad.sslmode == "disable":
                            assert await tree_value(owner.token) is False
                    async with db.in_tenant(tenant) as tx:
                        await tx.execute(
                            "UPDATE df.sources SET config=$2::jsonb WHERE id=$1",
                            source.id,
                            config.model_dump_json(),
                        )
                    nonlocal wrong_pin
                    wrong_pin = True
                    try:
                        wrong_address = await query()
                        assert (
                            wrong_address.status_code != 200
                            and "138****1111" not in wrong_address.text
                        )
                    finally:
                        wrong_pin = False
                    # Actual native cursor exists with private CA file still held.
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
                        assert paths[-1].exists()
                        denied = await client.post(
                            f"/api/v1/queries/{qid}/cancel", headers=headers(peer.token)
                        )
                        assert denied.status_code == 404
                        canceled = await client.post(
                            f"/api/v1/queries/{qid}/cancel", headers=headers(owner.token)
                        )
                        assert canceled.status_code == 204, canceled.text
                        query_result = await pending
                        assert query_result.status_code == 409, query_result.text
                        assert not paths[-1].exists()
                    finally:
                        if not pending.done():
                            pending.cancel()
                            await asyncio.gather(pending, return_exceptions=True)
                        await admin.execute("DELETE FROM public.orders WHERE id>=3")
                    async with db.in_tenant(tenant) as tx:
                        audit = await tx.fetchrow(
                            "SELECT status,error_code,rows_returned FROM df.access_log "
                            "WHERE query_id=$1",
                            qid,
                        )
                        assert audit and tuple(audit.values()) == ("cancelled", "query_canceled", 0)
            finally:
                assert await asyncio.to_thread(assembly.close)
                assert all(not path.exists() for path in paths)
        finally:
            await admin.close()

    run(with_db(migrated_db, body))
