"""Real PG registration retirement through page API, never touching source data."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest

from datafoundation.actions.definitions import Definition, Definitions
from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, service
from datafoundation.connect.catalog_routes import router as catalog
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.http.dataset_routes import router as details
from datafoundation.connect.source import PostgresConfig
from datafoundation.connect.source_routes import router as sources
from datafoundation.jobs.queue import cancel, claim, enqueue, finish
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytest_plugins = ["tests.live.connect.test_postgres_probe"]


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("12:12-04")
def test_actual_dependency_checked_metadata_retirement(
    migrated_db: MetaDb,
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
    live_dsn: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, policy, _, _ = target
    monkeypatch.setattr(service, "pin_target", getattr(postgres, "pin_target"))  # noqa:B009
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        native = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        try:
            await native.execute(
                "CREATE TABLE public.devices(id integer PRIMARY KEY,name text);"
                "INSERT INTO public.devices VALUES(1,'preserved')"
            )
            assert (
                config.username.startswith("reader_") and config.username.replace("_", "").isalnum()
            )
            await native.execute(
                f"GRANT SELECT,UPDATE ON public.orders,public.devices TO {config.username}"
            )  # noqa:S608
            tenant, foreign = await new_tenant(db), await new_tenant(db)
            owner = await new_member(db, tenant, identity="owner")
            manager = await new_member(db, tenant, identity="admin")
            member = await new_member(db, tenant)
            outsider = await new_member(db, foreign, identity="owner")
            for tid in (tenant, foreign):
                async with db.in_tenant(tid) as tx:
                    await tx.execute(
                        "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                    )
                    await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            principal = await resolve_session(db, owner.token)
            app = create_app(settings, db, StaticReadiness(), routers=[sources, catalog, details])

            def auth(token: str, csrf: bool = True) -> dict[str, str]:
                headers = {"cookie": f"__Host-df_session={token}; __Host-df_csrf=x"}
                if csrf:
                    headers["x-csrf-token"] = "x"
                return headers

            own, mgr, limited, other = (
                auth(owner.token),
                auth(manager.token),
                auth(member.token),
                auth(outsider.token),
            )
            registry = Registry()
            register_discovery(registry, settings)
            entry = registry.get("source_discovery")
            assert entry is not None

            async def discover(source_id: UUID, *, reschedule: bool = False) -> dict[str, UUID]:
                if reschedule:
                    await service.SourceService(db, settings.master_key, policy).discover(
                        principal, source_id
                    )
                job = await claim(db, ("source_discovery",), 2, "retirement-worker")
                assert job is not None and job.target_id == source_id
                assert entry is not None
                result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
                assert (
                    result is not None and result["object_count"] == 2 and not result["truncated"]
                )
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, job, "done", result=result)
                    rows = await tx.fetch(
                        """SELECT o.id,o.object_name FROM df.source_objects o
                        WHERE o.discovery_id=(SELECT id FROM df.source_discoveries
                            WHERE source_id=$1 ORDER BY seq DESC LIMIT 1)""",
                        source_id,
                    )
                    return {r["object_name"]: r["id"] for r in rows}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as api:
                pg = await api.post(
                    "/api/v1/sources",
                    headers=own,
                    json={
                        "key": "retire_data",
                        "name": "Retirement fixture",
                        "type": "postgresql",
                        "config": config.model_dump(mode="json"),
                        "credentials": {"password": password.reveal()},
                        "allow_actions": True,
                    },
                )
                assert pg.status_code == 201, pg.text
                source_id = UUID(pg.json()["id"])
                surl = f"/api/v1/sources/{source_id}"
                assert (await api.post(surl + "/test", headers=own)).json()["ok"]
                assert (await api.post(surl + "/enable", headers=own)).status_code == 200
                objects = await discover(source_id)

                async def register(
                    obj: UUID, request_headers: dict[str, str] = own
                ) -> dict[str, Any]:
                    reply = await api.post(
                        "/api/v1/datasets",
                        headers=request_headers,
                        json={
                            "source_id": str(source_id),
                            "source_config_version": 1,
                            "method": "table",
                            "object_id": str(obj),
                        },
                    )
                    assert reply.status_code == 201, reply.text
                    assert reply.json()["catalog_job_id"] is None
                    value = reply.json()
                    assert isinstance(value, dict)
                    return value

                orders = await register(objects["orders"])
                devices = await register(objects["devices"])
                dsid, device_id = UUID(orders["id"]), UUID(devices["id"])
                url = f"/api/v1/datasets/{dsid}"

                async def current(path: str = url, headers: dict[str, str] = own) -> dict[str, Any]:
                    response = await api.get(path, headers=headers)
                    assert response.status_code == 200, response.text
                    value = response.json()
                    assert isinstance(value, dict)
                    return value

                def stamp(view: dict[str, Any]) -> dict[str, Any]:
                    return {
                        "confirm": True,
                        "if_updated_at": view["updated_at"],
                        "policy_version": view["policy_version"],
                    }

                async def retire(
                    body: dict[str, Any], headers: dict[str, str] = own, path: str = url
                ) -> httpx.Response:
                    return await api.request("DELETE", path, headers=headers, json=body)

                old_stamp = stamp(await current())
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.feature_grants SET features="
                        "ARRAY['df.dataset.manage','df.catalog.view'] "
                        "WHERE role_key IN ('admin','member')"
                    )
                    # The ordinary admin's seeded all-resource policy would
                    # also discover the action. Test a current delegated admin
                    # with explicit dataset management and no hidden action grant.
                    await tx.execute(
                        "DELETE FROM df.grants WHERE subject_type='role' AND subject_ref='admin'"
                    )
                    for uid, dataset, actions in (
                        (manager.user_id, dsid, ["discover", "manage"]),
                        (manager.user_id, device_id, ["discover", "manage"]),
                        (member.user_id, dsid, ["discover", "query"]),
                    ):
                        await tx.execute(
                            """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,
                                resource_type,resource_ref,actions,column_default)
                            VALUES($1,'member',$2,'dataset',$3,$4,'visible')""",
                            tenant,
                            str(uid),
                            str(dataset),
                            actions,
                        )
                    general = await tx.fetchval(
                        """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                            resource_ref,actions)
                            VALUES($1,'member',$2,'source',$3,ARRAY['discover'])
                            RETURNING id""",
                        tenant,
                        str(manager.user_id),
                        str(source_id),
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                    old_physical = await tx.fetchval(
                        "SELECT physical::text FROM df.datasets WHERE id=$1", dsid
                    )
                    old_cols = await tx.fetch(
                        "SELECT id FROM df.dataset_columns WHERE dataset_id=$1", dsid
                    )
                valid = stamp(await current())
                assert (await retire(old_stamp)).status_code == 409
                assert (await retire(valid | {"confirm": False})).status_code == 422
                assert (await retire(valid, headers=auth(owner.token, False))).status_code == 403
                assert (await retire(valid, headers=other)).status_code == 404
                assert (await retire(valid, headers=limited)).status_code == 403

                # A real current non-owner manager can delete dependency-free
                # metadata; the source relation remains byte-for-byte unchanged.
                device_url = f"/api/v1/datasets/{device_id}"
                device_view = await current(device_url, mgr)
                assert (
                    "manage" in device_view["my_actions"] and "retire" in device_view["my_actions"]
                )
                # The exact FK allowlist must remain fail-closed for an
                # unexpected empty reference table, not only actual rows.
                await migrated_db.super_execute(
                    "CREATE TABLE df.retirement_unknown_probe(tenant_id uuid,dataset_id uuid,"
                    "FOREIGN KEY(tenant_id,dataset_id) REFERENCES df.datasets(tenant_id,id))"
                )
                try:
                    unknown = await retire(stamp(device_view), mgr, device_url)
                    assert unknown.status_code == 409
                    assert unknown.json()["error"]["details"] == [
                        {"kind": "dependency", "id": None, "name": None, "effect": "blocked"}
                    ]
                finally:
                    await migrated_db.super_execute("DROP TABLE df.retirement_unknown_probe")
                deleted = await retire(stamp(device_view), mgr, device_url)
                assert deleted.status_code == 204, deleted.text
                assert (
                    await native.fetchval("SELECT name FROM public.devices WHERE id=1")
                    == "preserved"
                )

                # Real action definition is a dependency even when disabled,
                # and its native physical identity never leaks to a manager.
                defs = Definitions(db)
                action = await defs.create(
                    principal,
                    Definition(
                        "change_order",
                        "Change order",
                        "Synthetic action target",
                        source_id,
                        {
                            "kind": "sql",
                            "statement": "UPDATE public.orders SET amount=:amount WHERE id=:id",
                            "target_table": "public.orders",
                            "where_mode": "key",
                        },
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["id", "amount"],
                            "properties": {"id": {"type": "integer"}, "amount": {"type": "number"}},
                        },
                        "Change {{params.id}}",
                        max_affected_rows=1,
                    ),
                )
                valid = stamp(await current())
                blocked = await retire(valid)
                assert blocked.status_code == 409, blocked.text
                assert str(action) in blocked.text and "Change order" in blocked.text
                hidden = await retire(stamp(await current(headers=mgr)), mgr)
                assert hidden.status_code == 409 and str(action) not in hidden.text
                assert hidden.json()["error"]["details"] == [
                    {"kind": "dependency", "id": None, "name": None, "effect": "blocked"}
                ]
                await defs.delete(principal, action)

                # FK cascade and executable JSON/SQL references remain intact
                # when retirement is blocked; no hidden IDs or SQL are returned.
                async with db.in_tenant(tenant) as tx:
                    rule = await tx.fetchval(
                        """INSERT INTO df.quality_rules(tenant_id,dataset_id,name,type,params,
                           run_on,owner_id) VALUES($1,$2,'Rule','row_count','{}','manual',$3)
                           RETURNING id""",
                        tenant,
                        dsid,
                        owner.user_id,
                    )
                blocked = await retire(stamp(await current()))
                assert blocked.status_code == 409 and str(rule) not in blocked.text
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval("SELECT id FROM df.quality_rules WHERE id=$1", rule)
                        == rule
                    )
                    await tx.execute("DELETE FROM df.quality_rules WHERE id=$1", rule)
                    await tx.execute(
                        "INSERT INTO df.semantic_drafts(tenant_id,base_seq,doc)"
                        " VALUES($1,0,$2::jsonb)",
                        tenant,
                        json.dumps({"semantic_models": [{"dataset": "retire_data.orders"}]}),
                    )
                assert (await retire(stamp(await current()))).status_code == 409
                async with db.in_tenant(tenant) as tx:
                    await tx.execute("DELETE FROM df.semantic_drafts WHERE tenant_id=$1", tenant)
                    export_id = await tx.fetchval(
                        """INSERT INTO df.exports(tenant_id,requested_by,kind,format,spec)
                        VALUES($1,$2,'query','csv',$3::jsonb) RETURNING id""",
                        tenant,
                        owner.user_id,
                        json.dumps({"sql": 'SELECT amount FROM "retire_data"."orders"'}),
                    )
                assert (await retire(stamp(await current()))).status_code == 409
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.exports SET status='canceled' WHERE id=$1", export_id
                    )
                    audit_id = await tx.fetchval(
                        """INSERT INTO df.access_log(tenant_id,request_id,channel,origin,
                           principal_kind,principal_id,datasets,status)
                        VALUES($1,$2,'web','console','member',$3,$4::jsonb,'ok') RETURNING id""",
                        tenant,
                        uuid4(),
                        str(owner.user_id),
                        json.dumps([{"id": str(dsid)}]),
                    )

                # A concurrent admission holding the actual tenant dependency
                # mutation lock must win or lose atomically; deletion may not
                # use a stale empty dependency inventory.
                valid = stamp(await current())
                async with db.in_tenant(tenant) as tx:
                    await tx.fetchval("SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", tenant)
                    job = await enqueue(
                        tx,
                        tenant_id=tenant,
                        kind="ai_catalog",
                        target_id=dsid,
                        idempotency_key=f"retire-fixture:{uuid4()}",
                    )
                    assert job is not None
                    waiting = asyncio.create_task(retire(valid))
                    await asyncio.sleep(0.05)
                    assert not waiting.done()
                rejected = await waiting
                assert rejected.status_code == 409 and str(job) not in rejected.text
                async with db.in_tenant(tenant) as tx:
                    assert await tx.fetchval("SELECT id FROM df.datasets WHERE id=$1", dsid) == dsid
                    assert await cancel(tx, job)

                # Same config and same shape, but a different actual PG OID.
                # Old permissions/columns must stay retired until the true
                # owner explicitly deletes only the old logical registration.
                old_oid = await native.fetchval("SELECT 'public.orders'::regclass::oid::bigint")
                await native.execute(
                    "DROP TABLE public.orders; CREATE TABLE public.orders"
                    "(id integer PRIMARY KEY,amount numeric(12,2),note text);"
                    "INSERT INTO public.orders VALUES(1,999,'new-source-row')"
                )
                await native.execute(f"GRANT SELECT,UPDATE ON public.orders TO {config.username}")  # noqa:S608
                new_oid = await native.fetchval("SELECT 'public.orders'::regclass::oid::bigint")
                assert new_oid != old_oid
                objects = await discover(source_id, reschedule=True)
                stale = await current()
                assert stale["freshness"]["stale"] and stale["columns"] == []
                assert "retire" in stale["my_actions"] and "manage" not in stale["my_actions"]
                mgr_stale = await current(headers=mgr)
                assert (
                    "retire" not in mgr_stale["my_actions"] and mgr_stale["policy_version"] is None
                )
                assert (await retire(stamp(stale), mgr)).status_code == 403
                assert (await retire(valid)).status_code == 409
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT physical::text FROM df.datasets WHERE id=$1", dsid
                        )
                        == old_physical
                    )
                removed = await retire(stamp(stale))
                assert removed.status_code == 204, removed.text
                assert (await api.get(url, headers=own)).status_code == 404
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.dataset_columns WHERE dataset_id=$1", dsid
                        )
                        == 0
                    )
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.grants WHERE resource_type='dataset'"
                            " AND resource_ref=$1",
                            str(dsid),
                        )
                        == 0
                    )
                    assert (
                        await tx.fetchval("SELECT id FROM df.grants WHERE id=$1", general)
                        == general
                    )
                    assert (
                        await tx.fetchval("SELECT id FROM df.access_log WHERE id=$1", audit_id)
                        == audit_id
                    )
                    assert (
                        await tx.fetchval("SELECT id FROM df.sources WHERE id=$1", source_id)
                        == source_id
                    )
                    assert (
                        await tx.fetchval("SELECT id FROM df.exports WHERE id=$1", export_id)
                        == export_id
                    )
                    assert (
                        await tx.fetchval(
                            """SELECT count(*) FROM df.audit_log
                        WHERE target_id=$1 AND action IN ('dataset.create','dataset.delete')""",
                            str(dsid),
                        )
                        == 2
                    )
                assert await native.fetchval("SELECT amount FROM public.orders WHERE id=1") == 999
                assert (
                    await native.fetchval("SELECT 'public.orders'::regclass::oid::bigint")
                    == new_oid
                )
                fresh = await register(objects["orders"])
                assert fresh["id"] != str(dsid) and fresh["full_name"] == orders["full_name"]
                assert not ({c["id"] for c in fresh["columns"]} & {str(r["id"]) for r in old_cols})
                assert (
                    await api.get(f"/api/v1/datasets/{fresh['id']}", headers=limited)
                ).status_code == 404

                # Durable initial-sync registration intent is itself a
                # dependency after 0021, even if the sync definition's source
                # later changes. An attempted target can be an already present
                # ID after an interrupted/partial registration: never retire it.
                fresh_id = UUID(fresh["id"])
                target_id = UUID((await register(objects["devices"]))["id"])
                journal_id, sync_id, run_id = uuid4(), uuid4(), uuid4()
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        """INSERT INTO df.syncs(id,tenant_id,name,source_dataset_id,
                           target_name,mode,schedule,owner_id)
                           VALUES($1,$2,'private journal fixture',$3,'journal_target','full',
                                  '{"type":"manual"}',$4)""",
                        sync_id,
                        tenant,
                        fresh_id,
                        owner.user_id,
                    )
                    sync_job = await enqueue(
                        tx,
                        tenant_id=tenant,
                        kind="sync_run",
                        target_id=sync_id,
                        idempotency_key=f"journal-fixture:{run_id}",
                        payload={"run_id": str(run_id)},
                        requested_by=owner.user_id,
                    )
                    assert sync_job is not None
                    await tx.execute(
                        """INSERT INTO df.sync_runs(id,tenant_id,sync_id,trigger,status,mode,job_id)
                           VALUES($1,$2,$3,'manual','running','full',$4)""",
                        run_id,
                        tenant,
                        sync_id,
                        sync_job,
                    )
                claimed = await claim(db, ("sync_run",), 2, "journal-fixture")
                assert claimed is not None and claimed.id == sync_job
                async with db.in_tenant(tenant) as tx:
                    # Real durable row with real sync/run/job references;
                    # no native write or source success is simulated.
                    await tx.execute(
                        """INSERT INTO df.sync_initial_attempts(
                           id,tenant_id,sync_id,run_id,job_id,job_attempt,owner_id,
                           source_dataset_id,target_dataset_id,target_name,sync_updated_at,
                           dataset_updated_at,definition_sha256,source_generation_sha256,
                           source_config_version,policy_version,org_authz_version,
                           epoch_generation,epoch_active,input_rows,retained_bytes)
                           SELECT $1,$2,s.id,$3,$4,$5,$6,d.id,$7,s.target_name,s.updated_at,
                                  d.updated_at,$8,$9,1,t.policy_version,t.org_authz_version,1,1,0,0
                             FROM df.syncs s JOIN df.datasets d ON d.id=s.source_dataset_id
                             JOIN df.tenants t ON t.id=s.tenant_id WHERE s.id=$10""",
                        journal_id,
                        tenant,
                        run_id,
                        sync_job,
                        claimed.attempts,
                        owner.user_id,
                        target_id,
                        "a" * 64,
                        "b" * 64,
                        sync_id,
                    )
                    assert await finish(tx, claimed, "canceled")
                    await tx.execute(
                        "UPDATE df.sync_runs SET status='canceled' WHERE id=$1", run_id
                    )
                    for dataset_id in (fresh_id, target_id):
                        await tx.execute(
                            """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,
                                resource_type,resource_ref,actions,column_default)
                               VALUES($1,'member',$2,'dataset',$3,ARRAY['discover','manage'],
                                      'visible')""",
                            tenant,
                            str(manager.user_id),
                            str(dataset_id),
                        )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")

                async def journal_blocks(id_: UUID) -> None:
                    path = f"/api/v1/datasets/{id_}"
                    response = await retire(stamp(await current(path, mgr)), mgr, path)
                    assert response.status_code == 409, response.text
                    assert response.json()["error"]["details"] == [
                        {"kind": "dependency", "id": None, "name": None, "effect": "blocked"}
                    ]
                    for private in (journal_id, sync_id, run_id, sync_job):
                        assert str(private) not in response.text
                    assert "private journal fixture" not in response.text
                    assert "journal_target" not in response.text
                    assert "a" * 64 not in response.text and "b" * 64 not in response.text

                # No df.syncs target FK or active job references this target.
                await journal_blocks(target_id)
                async with db.in_tenant(tenant) as tx:
                    # Simulate a later configuration edit. The immutable
                    # initial-attempt source still blocks the prior source.
                    await tx.execute(
                        "UPDATE df.syncs SET source_dataset_id=$2 WHERE id=$1", sync_id, target_id
                    )
                await journal_blocks(fresh_id)
                async with db.in_tenant(tenant) as tx:
                    kept = await tx.fetchrow(
                        """SELECT source_dataset_id,target_dataset_id FROM df.sync_initial_attempts
                           WHERE id=$1""",
                        journal_id,
                    )
                    assert kept is not None
                    assert (kept["source_dataset_id"], kept["target_dataset_id"]) == (
                        fresh_id,
                        target_id,
                    )
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.datasets WHERE id=ANY($1::uuid[])",
                            [fresh_id, target_id],
                        )
                        == 2
                    )
                assert (
                    await native.fetchval("SELECT name FROM public.devices WHERE id=1")
                    == "preserved"
                )
                assert await native.fetchval("SELECT amount FROM public.orders WHERE id=1") == 999
        finally:
            await native.close()

    run(with_db(migrated_db, body))
