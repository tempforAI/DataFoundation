"""Real bounded PG source-object sample, policy, audit and revocation."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, service, source_sample
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.connect.source_sample_routes import router
from datafoundation.jobs.queue import claim
from datafoundation.jobs.registry import JobContext, Registry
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


def _headers(token: str) -> dict[str, str]:
    return {"cookie": f"__Host-df_session={token}"}


@pytest.mark.security
@pytest.mark.req("06:C-09")
def test_real_source_sample_bounds_acl_no_values_in_audit_and_revocation(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    live_dsn: Callable[[str], str],
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, policy, _, _ = target
    monkeypatch.setattr(service, "pin_target", vars(postgres)["pin_target"])
    settings = load_settings(
        base_env(DF_MASTER_KEY=base64.b64encode(bytes(range(32))).decode()), Role.SERVER
    )
    marker = "private-marker-" + "数" * 5000

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant, other = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        peer = await new_member(db, tenant)
        manager = await new_member(db, tenant)
        outsider = await new_member(db, other, identity="owner")
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.feature_grants SET features=ARRAY['df.source.manage'] "
                "WHERE role_key='member'"
            )
        admin = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        try:
            await admin.execute("ALTER TABLE public.orders ADD COLUMN payload bytea")
            additions = ",".join(f"ADD COLUMN c{i} integer" for i in range(52))
            await admin.execute(f"ALTER TABLE public.orders {additions}")  # noqa: S608
            await admin.execute(
                "INSERT INTO public.orders(id,amount) SELECT i,i FROM generate_series(3,25) i"
            )
            await admin.execute("UPDATE public.orders SET note=$1,payload=$2", marker, bytes(4096))
            await admin.execute("""
                CREATE TABLE public.sample_empty(id integer);
                CREATE VIEW public.sample_view AS SELECT id FROM public.orders;
                CREATE MATERIALIZED VIEW public.sample_mv AS SELECT id FROM public.orders;
                CREATE TABLE public.sample_partition(id integer) PARTITION BY RANGE(id);
                CREATE TABLE public.sample_child PARTITION OF public.sample_partition
                  FOR VALUES FROM (0) TO (100)
            """)
            assert config.username.startswith("reader_") and config.username[7:].isalnum()
            await admin.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {config.username}")  # noqa: S608

            principal = await resolve_session(db, owner.token)
            svc = service.SourceService(db, settings.master_key, policy)
            source = await svc.create(
                principal, DatabaseSource("orders", "Orders", "postgresql", config), password
            )
            assert (await svc.test(principal, source.id)).ok
            await svc.enable(principal, source.id)
            registry = Registry()
            register_discovery(registry, settings)
            entry = registry.get("source_discovery")
            assert entry is not None
            claimed = await claim(db, ("source_discovery",), 2, "synthetic-sample")
            assert claimed is not None
            discovered = await entry.handler(JobContext(db, claimed, SYSTEM_CLOCK))
            assert discovered is not None and discovered["truncated"] is False
            async with db.in_tenant(tenant) as tx:
                objects = await tx.fetch(
                    """SELECT o.id,o.object_name,o.object_kind,o.native_identity::text
                    FROM df.source_objects o
                    JOIN df.source_discoveries d ON d.tenant_id=o.tenant_id
                    AND d.id=o.discovery_id WHERE d.source_id=$1""",
                    source.id,
                )
                obj = next(row["id"] for row in objects if row["object_name"] == "orders")
                empty_obj = next(
                    row["id"] for row in objects if row["object_name"] == "sample_empty"
                )
                identity = json.loads(
                    next(row["native_identity"] for row in objects if row["id"] == obj)
                )
                view = next(row["id"] for row in objects if row["object_name"] == "sample_view")
                assert next(row["object_kind"] for row in objects if row["id"] == view) == "view"
                materialized = next(
                    row["id"] for row in objects if row["object_name"] == "sample_mv"
                )
                partition = next(
                    row["id"] for row in objects if row["object_name"] == "sample_partition"
                )
                assert (
                    next(row["object_kind"] for row in objects if row["id"] == materialized)
                    == "view"
                )
                assert (
                    next(row["object_kind"] for row in objects if row["id"] == partition) == "table"
                )

                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions) VALUES($1,'member',$2,'source',$3,ARRAY['manage'])""",
                    tenant,
                    str(manager.user_id),
                    str(source.id),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            app = create_app(settings, db, StaticReadiness(), routers=(router,))
            path = f"/api/v1/sources/{source.id}/objects/{obj}/sample"
            h = _headers(owner.token)
            success_requests: list[UUID] = []
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.example.test"
            ) as client:
                for token in (peer.token, outsider.token):
                    denied = await client.get(path, headers=_headers(token))
                    assert (
                        denied.status_code == 404
                        and denied.json()["error"]["code"] == "source_object_not_found"
                    )
                unknown = await client.get(
                    f"/api/v1/sources/{source.id}/objects/{uuid4()}/sample", headers=h
                )
                view_denied = await client.get(
                    f"/api/v1/sources/{source.id}/objects/{view}/sample", headers=h
                )
                assert unknown.status_code == view_denied.status_code == 404
                for rejected in (materialized, partition):
                    blocked = await client.get(
                        f"/api/v1/sources/{source.id}/objects/{rejected}/sample", headers=h
                    )
                    assert blocked.status_code == 404
                invalid = await client.get(path, params={"limit": 21}, headers=h)
                assert invalid.status_code == 422
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.source_objects SET native_identity=NULL WHERE id=$1", obj
                    )
                assert (await client.get(path, headers=h)).status_code == 404
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.source_objects SET native_identity=$2::jsonb WHERE id=$1",
                        obj,
                        json.dumps(identity),
                    )
                empty = await client.get(
                    f"/api/v1/sources/{source.id}/objects/{empty_obj}/sample", headers=h
                )
                assert empty.status_code == 200 and empty.json()["rows"] == []
                success_requests.append(UUID(empty.headers["X-Request-ID"]))
                original_connect = postgres._connect
                # Real, same-name schema ABA inside the actual source read
                # transaction between metadata verification and final SELECT.
                # The lock remains on the original relation, not the schema.
                for populated in (False, True):
                    swapped = False

                    class RaceConnection:
                        def __init__(self, conn: Any, populate: bool) -> None:
                            self.conn = conn
                            self.populate = populate

                        def __getattr__(self, name: str) -> Any:
                            return getattr(self.conn, name)

                        async def fetch(self, sql: str, *args: Any) -> Any:
                            nonlocal swapped
                            if 'LEFT JOIN ONLY "public"."orders"' in sql and not swapped:
                                await admin.execute(
                                    "ALTER SCHEMA public RENAME TO original_public; "
                                    "CREATE SCHEMA public; CREATE TABLE public.orders "
                                    "(LIKE original_public.orders INCLUDING ALL)"
                                )
                                swapped = True
                                await admin.execute(
                                    f"GRANT USAGE ON SCHEMA public TO {config.username}; "
                                    f"GRANT SELECT ON public.orders TO {config.username}"  # noqa: S608
                                )
                                if self.populate:
                                    await admin.execute(
                                        "INSERT INTO public.orders(id,note) "
                                        "VALUES (999,'aba-private')"
                                    )
                            return await self.conn.fetch(sql, *args)

                    async def race_connect(
                        *args: Any, populate: bool = populated, **kwargs: Any
                    ) -> Any:
                        return RaceConnection(await original_connect(*args, **kwargs), populate)

                    monkeypatch.setattr(postgres, "_connect", race_connect)
                    try:
                        raced = await client.get(path, headers=h)
                        assert swapped and raced.status_code == 404, raced.text
                        assert raced.json()["error"]["code"] == "source_object_not_found"
                        assert "aba-private" not in raced.text
                    finally:
                        monkeypatch.setattr(postgres, "_connect", original_connect)
                        if swapped:
                            await admin.execute(
                                "DROP SCHEMA public CASCADE; "
                                "ALTER SCHEMA original_public RENAME TO public"
                            )
                result = await client.get(path, headers=h)
                assert result.status_code == 200
                success_requests.append(UUID(result.headers["X-Request-ID"]))
                payload = result.json()
                names = [col["name"] for col in payload["columns"]]
                assert len(names) == 50 and len(payload["rows"]) == 20 and payload["truncated"]
                assert names[:4] == ["id", "amount", "note", "payload"]
                for row in payload["rows"]:
                    assert row[2] == marker[:200] and row[3] == "<binary 4096 bytes>"
                    assert all(value is None or len(value) <= 200 for value in row)
                assert await admin.fetchval("SELECT count(*) FROM public.orders") == 25

                dataset = uuid4()
                ids = [uuid4() for _ in range(4)]
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                        source_id,physical,owner_id) VALUES($1,$2,'orders','orders','federated',
                        'table',$3,$4::jsonb,$5)""",
                        dataset,
                        tenant,
                        source.id,
                        json.dumps({"schema": "public", "table": "orders"}),
                        owner.user_id,
                    )
                    for i, (name, logical, native, sensitivity, pending) in enumerate(
                        (
                            ("id", "integer", "INTEGER", "public", False),
                            ("amount", "decimal(12,2)", "DECIMAL(12,2)", "public", False),
                            ("note", "string", "VARCHAR", "secret", False),
                            ("payload", "binary", "BLOB", "masked", True),
                        ),
                        1,
                    ):
                        await tx.execute(
                            """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                            logical_type,engine_type,sensitivity,sensitivity_pending)
                            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                            ids[i - 1],
                            tenant,
                            dataset,
                            i,
                            name,
                            logical,
                            native,
                            sensitivity,
                            pending,
                        )
                    # This manager owns source manage, but is row-restricted on
                    # the existing dataset. Source sample cannot bypass it.
                    await tx.execute(
                        """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                        resource_ref,actions,row_filter) VALUES($1,'member',$2,'dataset',$3,
                        ARRAY['query'],$4::jsonb)""",
                        tenant,
                        str(manager.user_id),
                        str(dataset),
                        json.dumps({"col": str(ids[0]), "op": "eq", "value": 1}),
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                # Existing legacy or stale binding cannot be interpreted as
                # an unregistered source object under the old grants.
                legacy = await client.get(path, headers=h)
                assert legacy.status_code == 404
                bound = {
                    "schema": "public",
                    "table": "orders",
                    "config_version": 1,
                    "discovery_id": claimed.payload["discovery_id"],
                    "native_identity": identity,
                }
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                        dataset,
                        json.dumps(dict(bound, config_version=2)),
                    )
                assert (await client.get(path, headers=h)).status_code == 404
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                        dataset,
                        json.dumps(
                            dict(
                                bound,
                                native_identity=dict(
                                    identity, relation_oid=identity["relation_oid"] + 1
                                ),
                            )
                        ),
                    )
                assert (await client.get(path, headers=h)).status_code == 404
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                        dataset,
                        json.dumps(bound),
                    )
                restricted = await client.get(path, headers=_headers(manager.token))
                assert restricted.status_code == 404
                result = await client.get(path, headers=h, params={"limit": 1})
                assert result.status_code == 200
                success_requests.append(UUID(result.headers["X-Request-ID"]))
                assert [c["name"] for c in result.json()["columns"]] == ["id", "amount"]
                assert "private-marker" not in result.text and "binary 4096" not in result.text
                assert len(result.json()["rows"]) == 1
                # The actual physical column type must still match the published
                # source snapshot, even if metadb generation has not changed.
                await admin.execute("ALTER TABLE public.orders ALTER COLUMN amount TYPE integer")
                stale = await client.get(path, headers=h)
                assert stale.status_code == 404
                await admin.execute(
                    "ALTER TABLE public.orders ALTER COLUMN amount TYPE numeric(12,2)"
                )

                await migrated_db.owner_fetch("REVOKE INSERT ON df.access_log FROM df_app")
                try:
                    audit_failed = await client.get(path, headers=h)
                    assert audit_failed.status_code == 503
                    assert audit_failed.json()["error"]["code"] == "audit_unavailable"
                finally:
                    await migrated_db.owner_fetch("GRANT INSERT ON df.access_log TO df_app")
                original_remote = source_sample._remote_sample

                async def revoke_after_fetch(*args: object) -> source_sample.SampleResult:
                    sample = await original_remote(*args)  # type: ignore[arg-type]
                    async with db.in_tenant(tenant) as tx:
                        await tx.execute(
                            """UPDATE df.web_sessions SET ended_at=clock_timestamp(),
                            end_reason='logout' WHERE id=$1""",
                            principal.session_id,
                        )
                    return sample

                monkeypatch.setattr(source_sample, "_remote_sample", revoke_after_fetch)
                revoked = await client.get(path, headers=h)
                assert revoked.status_code == 404 and "private-marker" not in revoked.text
                assert app.state.source_sample_admission.active == 0
            async with db.in_tenant(tenant) as tx:
                audits = await tx.fetch(
                    """SELECT request_id,status,error_code,rows_returned,sql_text,datasets::text
                    FROM df.access_log WHERE channel='web' AND origin='preview'"""
                )
                succeeded = [row for row in audits if row["status"] == "ok"]
                assert {row["request_id"] for row in succeeded} == set(success_requests)
                assert {row["rows_returned"] for row in succeeded} == {0, 1, 20}
                assert all(
                    row["sql_text"] == ""
                    and "private-marker" not in str(row)
                    and "aba-private" not in str(row)
                    for row in audits
                )
                assert all(row["rows_returned"] == 0 for row in audits if row["status"] != "ok")
                assert all("source_object" in row["datasets"] for row in audits)
                assert any(
                    row["request_id"] == UUID(revoked.headers["X-Request-ID"])
                    and row["status"] == "denied"
                    for row in audits
                )
        finally:
            await admin.close()

    run(with_db(migrated_db, body))
