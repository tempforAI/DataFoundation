"""Real direct table refresh and action generation safety across actual PG databases."""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
from sqlglot import exp

from datafoundation.actions.backend import ProductionBackend
from datafoundation.actions.definitions import Definition, Definitions
from datafoundation.actions.params import ActionFailure
from datafoundation.actions.runs import Actions, Caller
from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import action_postgres, postgres, service
from datafoundation.connect.catalog_routes import router as catalog
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.http.dataset_routes import router as datasets
from datafoundation.connect.source import PostgresConfig
from datafoundation.connect.source_routes import router as sources
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.decision import ColumnRule, decide
from datafoundation.policy.repository import load_snapshot_tx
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
def test_actual_direct_refresh_and_action_generation(
    migrated_db: MetaDb,
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
    live_dsn: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, policy, _, _ = target
    monkeypatch.setattr(service, "pin_target", getattr(postgres, "pin_target"))  # noqa:B009
    action_calls: list[tuple[str, int]] = []

    async def action_pin(_p: EgressPolicy, host: str, port: int) -> PinnedTarget:
        assert host == "127.0.0.1" and port == config.port
        action_calls.append((host, port))
        return PinnedTarget(host, ipaddress.ip_address(host), port)

    monkeypatch.setattr(action_postgres, "pin_target", action_pin)
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        clone_name = "generation_clone_" + uuid4().hex
        admin = await asyncpg.connect(live_dsn("pg16"))
        native = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        clone: asyncpg.Connection | None = None
        try:
            assert (
                config.username.startswith("reader_") and config.username.replace("_", "").isalnum()
            )
            await native.execute("""ALTER TABLE public.orders ADD COLUMN retire_me text;
                INSERT INTO public.orders(id,amount,note,retire_me)
                VALUES(1,10,'hidden-note','retired') ON CONFLICT(id) DO UPDATE
                SET amount=excluded.amount,note=excluded.note,retire_me=excluded.retire_me;
                CREATE TABLE public.legacy(id integer PRIMARY KEY,amount integer);
                INSERT INTO public.legacy VALUES(1,7)""")
            await native.execute(
                f"GRANT SELECT,UPDATE ON public.orders,public.legacy TO {config.username}"
            )  # noqa:S608
            await admin.execute(f"CREATE DATABASE {clone_name}")  # noqa:S608
            clone = await asyncpg.connect(live_dsn("pg16"), database=clone_name)
            await clone.execute("""CREATE TABLE public.orders(id integer PRIMARY KEY,amount bigint,
                note text,
                new_name text,password text,retire_me text);
                INSERT INTO public.orders(id,amount) VALUES(1,999)""")
            await clone.execute(f"GRANT SELECT,UPDATE ON public.orders TO {config.username}")  # noqa:S608
            tenant, foreign = await new_tenant(db), await new_tenant(db)
            owner = await new_member(db, tenant, identity="owner")
            member = await new_member(db, tenant)
            outsider = await new_member(db, foreign, identity="owner")
            for tid in (tenant, foreign):
                async with db.in_tenant(tid) as tx:
                    await tx.execute(
                        "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                    )
                    await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            principal = await resolve_session(db, owner.token)
            assert principal
            app = create_app(settings, db, StaticReadiness(), routers=[sources, catalog, datasets])

            def auth(token: str, csrf: bool = True) -> dict[str, str]:
                result = {"cookie": f"__Host-df_session={token}; __Host-df_csrf=x"}
                if csrf:
                    result["x-csrf-token"] = "x"
                return result

            own, limited, other = auth(owner.token), auth(member.token), auth(outsider.token)
            registry = Registry()
            register_discovery(registry, settings)
            entry = registry.get("source_discovery")
            assert entry is not None
            source_service = service.SourceService(db, settings.master_key, policy)

            async def discover(sid: UUID, manual: bool = True) -> dict[str, UUID]:
                if manual:
                    await source_service.discover(principal, sid)
                job = await claim(db, ("source_discovery",), 2, "refresh-worker")
                assert job is not None
                result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
                assert result is not None and not result["truncated"]
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, job, "done", result=result)
                    rows = await tx.fetch(
                        """SELECT id,object_name FROM df.source_objects WHERE discovery_id=
                        (SELECT id FROM df.source_discoveries WHERE source_id=$1
                         ORDER BY seq DESC LIMIT 1)""",
                        sid,
                    )
                    return {r["object_name"]: r["id"] for r in rows}

            backend = ProductionBackend(db, settings)
            acts = Actions(db, settings.master_key, backend)
            defs = Definitions(db)

            def definition(
                sid: UUID, key: str = "change_amount", table: str = "orders"
            ) -> Definition:
                return Definition(
                    key=key,
                    name="Change amount",
                    description="Synthetic generation action",
                    source_id=sid,
                    target={
                        "kind": "sql",
                        "statement": (
                            "UPDATE public.orders SET amount=:amount WHERE id=:id"
                            if table == "orders"
                            else "UPDATE public.legacy SET amount=:amount WHERE id=:id"
                        ),
                        "target_table": f"public.{table}",
                        "where_mode": "key",
                    },
                    params_schema={
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["id", "amount"],
                        "properties": {"id": {"type": "integer"}, "amount": {"type": "integer"}},
                    },
                    confirm_template="Change {{params.id}}",
                    max_affected_rows=1,
                )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as api:
                source = await api.post(
                    "/api/v1/sources",
                    headers=own,
                    json={
                        "key": "generation_data",
                        "name": "Generation",
                        "type": "postgresql",
                        "allow_actions": True,
                        "config": config.model_dump(mode="json"),
                        "credentials": {"password": password.reveal()},
                    },
                )
                assert source.status_code == 201, source.text
                sid = UUID(source.json()["id"])
                surl = f"/api/v1/sources/{sid}"
                assert (await api.post(surl + "/test", headers=own)).json()["ok"]
                assert (await api.post(surl + "/enable", headers=own)).status_code == 200
                obj = await discover(sid, False)
                reg = await api.post(
                    "/api/v1/datasets",
                    headers=own,
                    json={
                        "source_id": str(sid),
                        "source_config_version": 1,
                        "method": "table",
                        "object_id": str(obj["orders"]),
                        "hidden_columns": ["note"],
                    },
                )
                assert reg.status_code == 201, reg.text
                data = reg.json()
                dsid = UUID(data["id"])
                url = f"/api/v1/datasets/{dsid}"

                def stamp(value: dict[str, Any]) -> dict[str, Any]:
                    return {
                        "if_updated_at": value["updated_at"],
                        "policy_version": value["policy_version"],
                        "source_config_version": value["source_config_version"],
                    }

                async def detail() -> dict[str, Any]:
                    response = await api.get(url, headers=own)
                    assert response.status_code == 200, response.text
                    value = response.json()
                    assert isinstance(value, dict)
                    return value

                async with db.in_tenant(tenant) as tx:
                    hidden = await tx.fetchrow(
                        "SELECT id,removed_at,sensitivity,is_system FROM df.dataset_columns "
                        "WHERE dataset_id=$1 AND source_column='note'",
                        dsid,
                    )
                    assert (
                        hidden is not None
                        and hidden["removed_at"] is not None
                        and hidden["is_system"]
                        and hidden["sensitivity"] == "secret"
                    )
                    original = json.loads(
                        await tx.fetchval(
                            "SELECT physical::text FROM df.datasets WHERE id=$1", dsid
                        )
                    )
                    assert original["config_version"] == 1 and original["discovery_id"]
                    # A representative true historical metadata row has no
                    # generation, even though its source currently exists.
                    legacy = uuid4()
                    await tx.execute(
                        """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                        source_id,physical,owner_id)
                        VALUES($1,$2,'generation_data','legacy','federated','table',$3,
                        '{"schema":"public","table":"legacy"}',$4)""",
                        legacy,
                        tenant,
                        sid,
                        owner.user_id,
                    )
                    await tx.execute(
                        "INSERT INTO df.dataset_columns(tenant_id,dataset_id,ordinal,name, "
                        "source_column,logical_type,engine_type) "
                        "VALUES($1,$2,1,'id','id','integer','INTEGER')",
                        tenant,
                        legacy,
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                calls = len(action_calls)
                with pytest.raises(ActionFailure, match="action_changed"):
                    await defs.create(principal, definition(sid, "legacy_action", "legacy"))
                assert len(action_calls) == calls
                old = await detail()
                legacy_detail = await api.get(f"/api/v1/datasets/{legacy}", headers=own)
                assert (
                    legacy_detail.status_code == 200 and legacy_detail.json()["freshness"]["stale"]
                )
                not_bound = await api.post(
                    f"/api/v1/datasets/{legacy}/refresh",
                    headers=own,
                    json=stamp(legacy_detail.json()),
                )
                assert not_bound.status_code == 409
                approved = await api.patch(
                    url + "/columns",
                    headers=own,
                    json=stamp(old)
                    | {
                        "columns": [
                            {"name": "id", "sensitivity": "internal", "confirm_sensitivity": True},
                            {
                                "name": "amount",
                                "sensitivity": "internal",
                                "confirm_sensitivity": True,
                            },
                        ]
                    },
                )
                assert approved.status_code == 200, approved.text
                old = await detail()
                old_amount = UUID(next(c["id"] for c in old["columns"] if c["name"] == "amount"))
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                        resource_ref,
                        actions,row_filter,column_rules)
                        VALUES($1,'member',$2,'dataset',$3,ARRAY['discover','query'],
                        $4::jsonb,$5::jsonb)""",
                        tenant,
                        str(member.user_id),
                        str(dsid),
                        json.dumps({"col": str(old_amount), "op": "eq", "value": 10}),
                        json.dumps({str(old_amount): "visible"}),
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                action = await defs.create(principal, definition(sid))
                trial = Caller(tenant, owner.user_id, "web", uuid4(), trial=True, author_trial=True)
                trial_run = await acts.propose(trial, action, {"id": 1, "amount": 11})
                assert trial_run.affected == 1 and any("amount" in r for r in trial_run.rows)
                await defs.set_enabled(principal, action, True)
                caller = Caller(tenant, owner.user_id, "web", uuid4())
                before_drift = await acts.propose(caller, action, {"id": 1, "amount": 12})
                assert (
                    before_drift.affected == 1
                    and await native.fetchval("SELECT amount FROM public.orders WHERE id=1") == 10
                )
                # Real source structure change in the original verified DB.
                await native.execute("""ALTER TABLE public.orders ALTER COLUMN amount TYPE bigint;
                    ALTER TABLE public.orders DROP COLUMN retire_me;
                    ALTER TABLE public.orders ADD COLUMN new_name text, ADD COLUMN password text""")
                await discover(sid)
                d = await detail()
                assert d["schema_drift"] is not None
                calls = len(action_calls)
                with pytest.raises(ActionFailure, match="action_changed"):
                    await acts.propose(caller, action, {"id": 1, "amount": 13})
                failed = await acts.confirm(caller, before_drift.id, confirm_irreversible=True)
                assert failed.status == "failed" and len(action_calls) == calls
                # Old structure stamp fails; explicit owner refresh retires old UUIDs.
                assert (
                    await api.post(url + "/refresh", headers=other, json=stamp(d))
                ).status_code == 404
                assert (
                    await api.post(url + "/refresh", headers=limited, json=stamp(d))
                ).status_code == 403
                assert (
                    await api.post(
                        url + "/refresh",
                        headers=own,
                        json=stamp(d) | {"confirm_new_columns": ["note"]},
                    )
                ).status_code == 422
                refreshed = await api.post(url + "/refresh", headers=own, json=stamp(d))
                assert refreshed.status_code == 200, refreshed.text
                first = refreshed.json()
                assert first["refresh_pending"] and first["reviewable_new_columns"] == ["new_name"]
                visible = {c["name"]: c for c in first["columns"]}
                assert (
                    "retire_me" not in visible
                    and "note" not in visible
                    and "password" not in visible
                    and "new_name" not in visible
                )
                assert (
                    visible["amount"]["id"] != str(old_amount)
                    and visible["amount"]["sensitivity_pending"]
                )
                async with db.in_tenant(tenant) as tx:
                    retired = await tx.fetchrow(
                        "SELECT removed_at,name FROM df.dataset_columns WHERE id=$1", old_amount
                    )
                    assert (
                        retired is not None
                        and retired["removed_at"] is not None
                        and retired["name"].startswith("_df_retired_")
                    )
                    snap = await load_snapshot_tx(tx, tenant, member.user_id, "web")
                    ds = next(x for x in snap.datasets if x.id == dsid)
                    dec = decide(snap.principal, ds, "query", snap.grants, SYSTEM_CLOCK.now())
                    assert (
                        dec.rows == exp.false()
                        and dec.cols.get(UUID(visible["amount"]["id"])) != ColumnRule.VISIBLE
                    )
                confirmed = await api.post(
                    url + "/refresh",
                    headers=own,
                    json=stamp(first) | {"confirm_new_columns": ["new_name"]},
                )
                assert confirmed.status_code == 200, confirmed.text
                second = confirmed.json()
                assert not second["refresh_pending"] and second["schema_drift"] is None
                added = next(c for c in second["columns"] if c["name"] == "new_name")
                assert added["sensitivity"] == "masked" and added["sensitivity_pending"]
                # Same raw name as retired source column must not reactivate it.
                await native.execute("ALTER TABLE public.orders ADD COLUMN retire_me text")
                await discover(sid)
                d = await detail()
                denied = await api.post(
                    url + "/refresh",
                    headers=own,
                    json=stamp(d) | {"confirm_new_columns": ["retire_me"]},
                )
                assert denied.status_code == 422, denied.text
                done = await api.post(url + "/refresh", headers=own, json=stamp(d))
                assert done.status_code == 200, done.text
                assert "retire_me" not in [c["name"] for c in done.json()["columns"]]
                # Even existing owner action sees no old/new raw value while
                # the old identity remains retired and new one pending.
                guarded = await acts.propose(caller, action, {"id": 1, "amount": 14})
                assert guarded.affected == 1 and all("amount" not in r for r in guarded.rows)
                assert (
                    await acts.confirm(caller, guarded.id, confirm_irreversible=True)
                ).status == "running"
                queued = await claim(db, ("action_execute",), 2, "generation-action-worker")
                assert queued is not None
                # Real same-shaped replacement database, different source config generation.
                changed = await api.patch(
                    surl,
                    headers=own,
                    json={
                        "config_version": 1,
                        "config": config.model_dump(mode="json") | {"database": clone_name},
                    },
                )
                assert changed.status_code == 200 and changed.json()["config_version"] == 2, (
                    changed.text
                )
                await discover(sid)
                stale = await detail()
                assert stale["freshness"]["stale"] and stale["source_config_version"] == 2
                # Native identity drift retires every old column and strips management
                # capability. A stale client cannot recover it by guessing a policy stamp.
                assert stale["policy_version"] is not None and stale["columns"] == []
                assert "retire" in stale["my_actions"] and "manage" not in stale["my_actions"]
                async with db.in_tenant(tenant) as tx:
                    current_version = await tx.fetchval("SELECT policy_version FROM df.tenants")
                rejected = await api.post(
                    url + "/refresh",
                    headers=own,
                    json=stamp(stale) | {"policy_version": current_version},
                )
                assert rejected.status_code == 403, rejected.text
                calls = len(action_calls)
                with pytest.raises(ActionFailure, match="action_changed"):
                    await defs.create(principal, definition(sid, "replacement_action"))
                with pytest.raises(ActionFailure, match="action_changed"):
                    await acts.propose(caller, action, {"id": 1, "amount": 15})
                result = await acts.execute_job(JobContext(db, queued, SYSTEM_CLOCK))
                assert result == {"status": "failed"} and len(action_calls) == calls
                assert await clone.fetchval("SELECT amount FROM public.orders WHERE id=1") == 999
                assert await native.fetchval("SELECT amount FROM public.orders WHERE id=1") == 10
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, queued, "done", result=result)
                    after = json.loads(
                        await tx.fetchval(
                            "SELECT physical::text FROM df.datasets WHERE id=$1", dsid
                        )
                    )
                    assert after["config_version"] == original["config_version"] == 1
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.audit_log WHERE action='dataset.refresh'"
                        )
                        == 3
                    )
        finally:
            if clone is not None:
                await clone.close()
            await native.close()
            await admin.execute(f"DROP DATABASE IF EXISTS {clone_name}")  # noqa:S608
            await admin.close()

    run(with_db(migrated_db, body))
