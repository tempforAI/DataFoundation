"""Real landed immutable file and actual discovered PostgreSQL metadata mutations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, Settings, load_settings
from datafoundation.connect import postgres, service
from datafoundation.connect.catalog_routes import router as catalog
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.files import routes as file_routes
from datafoundation.connect.files.task import register as register_file
from datafoundation.connect.http.dataset_routes import router as datasets
from datafoundation.connect.source import PostgresConfig
from datafoundation.connect.source_routes import router as sources
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database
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
def test_real_registered_dataset_mutation(
    migrated_db: MetaDb,
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, _, _, _ = target
    monkeypatch.setattr(service, "pin_target", getattr(postgres, "pin_target"))  # noqa: B009
    root = tmp_path.resolve()
    for name in ("incoming", "files", "tmp/worker", "extensions"):
        (root / name).mkdir(parents=True)
    loaded = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant, foreign = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        manager = await new_member(db, tenant)
        viewer = await new_member(db, tenant)
        outsider = await new_member(db, foreign, identity="owner")
        for tid in (tenant, foreign):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        async with db.platform() as tx:
            await tx.execute("""INSERT INTO df.df_worker_heartbeats
                (worker_id,host,role,version,started_at,beat_at)
                VALUES('catalog-worker','fixture','worker','test',clock_timestamp(),clock_timestamp())""")
        app = create_app(
            settings,
            db,
            StaticReadiness(),
            routers=[sources, file_routes.router, catalog, datasets],
        )

        def auth(token: str, csrf: bool = True) -> dict[str, str]:
            h = {"cookie": f"__Host-df_session={token}; __Host-df_csrf=x"}
            if csrf:
                h["x-csrf-token"] = "x"
            return h

        own, limited, other, read_only = (
            auth(owner.token),
            auth(manager.token),
            auth(outsider.token),
            auth(viewer.token),
        )
        registry = Registry()
        register_file(registry, root, root / "extensions")
        register_discovery(registry, settings)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as api:
            f = await api.post(
                "/api/v1/sources",
                headers=own,
                json={"key": "file_catalog", "name": "Catalog file", "type": "file", "config": {}},
            )
            assert f.status_code == 201, f.text
            upload = await api.post(
                f"/api/v1/sources/{f.json()['id']}/files",
                headers=own,
                files={
                    "file": (
                        "fixture.csv",
                        b"id,note,bank,pwd\n1,fixture,111111,synthetic\n",
                        "text/csv",
                    ),
                    "options": (None, json.dumps({"delimiter": ","})),
                },
            )
            assert upload.status_code == 202, upload.text
            job = await claim(db, ("file_ingest",), 2, "catalog-worker")
            assert job is not None
            entry = registry.get("file_ingest")
            assert entry is not None
            result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
            async with db.in_tenant(tenant) as tx:
                assert await finish(tx, job, "done", result=result)
            landing = await api.post(
                f"/api/v1/file-versions/{upload.json()['file_version_id']}/land",
                headers=own,
                json={"sheets": [{"name": "CSV", "table_name": "fixture"}]},
            )
            assert landing.status_code == 202, landing.text
            job = await claim(db, ("file_ingest",), 2, "catalog-worker")
            assert job is not None and str(job.id) == landing.json()["job_id"]
            landed = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
            assert landed == {"dataset_count": 1, "row_count": 1}
            async with db.in_tenant(tenant) as tx:
                assert await finish(tx, job, "done", result=landed)
                file_id = await tx.fetchval("SELECT id FROM df.datasets WHERE kind='lake'")
            assert isinstance(file_id, UUID)
            url = f"/api/v1/datasets/{file_id}"

            async def current(headers: dict[str, str] = own) -> dict[str, Any]:
                response = await api.get(url, headers=headers)
                assert response.status_code == 200, response.text
                return cast(dict[str, Any], response.json())

            def stamp(v: dict[str, Any]) -> dict[str, Any]:
                return {
                    "if_updated_at": v["updated_at"],
                    "policy_version": v["policy_version"],
                    "source_config_version": v["source_config_version"],
                }

            before = await current()
            v = stamp(before)
            assert before["kind"] == "lake" and v["policy_version"] is not None
            assert (
                await api.patch(url, headers=auth(owner.token, False), json=v | {"label": "x"})
            ).status_code == 403
            assert (await api.patch(url, headers=other, json=v | {"label": "x"})).status_code == 404
            assert (
                await api.patch(url, headers=read_only, json=v | {"label": "x"})
            ).status_code == 403
            assert (await api.patch(url, headers=own, json=v | {"physical": {}})).status_code == 422
            assert (
                await api.patch(url, headers=own, json=v | {"name": "new_name"})
            ).status_code == 409
            assert (
                await api.patch(url, headers=own, json=v | {"owner_id": str(outsider.user_id)})
            ).status_code == 422
            assert (
                await api.patch(url, headers=own, json=v | {"primary_key": ["id"]})
            ).status_code == 422
            updated = await api.patch(
                url, headers=own, json=v | {"label": "Edited catalog", "required_filters": ["id"]}
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["label"] == "Edited catalog" and updated.json()[
                "required_filters"
            ] == ["id"]
            assert (
                await api.patch(url, headers=own, json=v | {"label": "Stale"})
            ).status_code == 409
            assert (
                await api.patch(
                    url, headers=own, json=stamp(updated.json()) | {"required_filters": []}
                )
            ).status_code == 422
            # Genuine column classification through the same shared code as HTTP API.
            reviewed = await api.patch(
                url + "/columns",
                headers=own,
                json=stamp(updated.json())
                | {
                    "columns": [
                        {
                            "name": "bank",
                            "semantic_type": "bank",
                            "sensitivity": "secret",
                            "confirm_sensitivity": True,
                        },
                        {"name": "note", "sensitivity": "masked", "confirm_sensitivity": True},
                        {"name": "id", "sensitivity": "internal", "confirm_sensitivity": True},
                    ]
                },
            )
            assert reviewed.status_code == 200, reviewed.text
            columns = {c["name"]: c for c in reviewed.json()["columns"]}
            assert (
                columns["bank"]["sensitivity"] == "secret"
                and not columns["id"]["sensitivity_pending"]
            )
            v2 = stamp(await current())
            assert (
                await api.patch(
                    url + "/columns",
                    headers=own,
                    json=v2
                    | {
                        "columns": [
                            {"name": "bank", "semantic_type": "text", "sensitivity": "internal"}
                        ]
                    },
                )
            ).status_code == 422
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.dataset_columns SET suspected_credential=true,sensitivity='secret' "
                    "WHERE dataset_id=$1 AND name='pwd'",
                    file_id,
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            newer = await current()
            assert (
                await api.patch(
                    url + "/columns",
                    headers=own,
                    json=stamp(newer) | {"columns": [{"name": "pwd", "sensitivity": "internal"}]},
                )
            ).status_code == 403
            # Atomic failure: neither metadata nor audit may survive a later invalid column.
            async with db.in_tenant(tenant) as tx:
                audit_before = await tx.fetchval(
                    "SELECT count(*) FROM df.audit_log WHERE target_id=$1", str(file_id)
                )
            failed = await api.patch(
                url + "/columns",
                headers=own,
                json=stamp(newer)
                | {
                    "columns": [
                        {"name": "note", "label": "Must roll back"},
                        {"name": "missing", "label": "bad"},
                    ]
                },
            )
            assert failed.status_code == 422, failed.text
            assert (
                next(c for c in (await current())["columns"] if c["name"] == "note")["label"]
                != "Must roll back"
            )
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.audit_log WHERE target_id=$1", str(file_id)
                    )
                    == audit_before
                )
                await tx.execute(
                    "UPDATE df.feature_grants SET "
                    "features=ARRAY['df.catalog.view','df.dataset.manage','df.policy.manage'] "
                    "WHERE role_key='member'"
                )
                ids = {
                    r["name"]: r["id"]
                    for r in await tx.fetch(
                        "SELECT id,name FROM df.dataset_columns WHERE dataset_id=$1", file_id
                    )
                }
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions,row_filter,column_rules)
                    VALUES($1,'member',$2,'dataset',$3,ARRAY['discover','query','manage'],$4::jsonb,$5::jsonb)""",
                    tenant,
                    str(manager.user_id),
                    str(file_id),
                    json.dumps({"col": str(ids["id"]), "op": "eq", "value": 1}),
                    json.dumps(
                        {
                            str(ids["note"]): "visible",
                            str(ids["bank"]): "hidden",
                            str(ids["pwd"]): "hidden",
                        }
                    ),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            mv = await current(limited)
            assert (
                "bank" not in [c["name"] for c in mv["columns"]]
                and mv["policy_version"] is not None
            )
            restricted = await api.patch(
                url + "/columns",
                headers=limited,
                json=stamp(mv) | {"columns": [{"name": "note", "sensitivity": "internal"}]},
            )
            assert (
                restricted.status_code == 403
                and restricted.json()["error"]["code"] == "grant_exceeds_own"
            )
            hidden = await api.patch(
                url + "/columns",
                headers=limited,
                json=stamp(mv) | {"columns": [{"name": "bank", "label": "bad"}]},
            )
            assert hidden.status_code == 422 and "bank" not in hidden.text
            # Actual PostgreSQL source discovery, then a synthetic existing
            # direct registration using the real exact discovered table/columns.
            pg = await api.post(
                "/api/v1/sources",
                headers=own,
                json={
                    "key": "pg_customer_catalog",
                    "name": "PG catalog",
                    "type": "postgresql",
                    "config": config.model_dump(mode="json"),
                    "credentials": {"password": password.reveal()},
                },
            )
            assert pg.status_code == 201, pg.text
            pgid = UUID(pg.json()["id"])
            purl = f"/api/v1/sources/{pgid}"
            assert (await api.post(purl + "/test", headers=own)).json()["ok"]
            assert (await api.post(purl + "/enable", headers=own)).status_code == 200
            discovery = await claim(db, ("source_discovery",), 2, "catalog-worker")
            assert discovery is not None
            handler = registry.get("source_discovery")
            assert handler is not None
            discovered = await handler.handler(JobContext(db, discovery, SYSTEM_CLOCK))
            assert discovered is not None and discovered["object_count"] == 1
            direct = uuid4()
            async with db.in_tenant(tenant) as tx:
                assert await finish(tx, discovery, "done", result=discovered)
                discovered_columns = await tx.fetch(
                    """SELECT c.name,c.logical_type FROM df.source_object_columns c
                    JOIN df.source_objects o ON o.id=c.object_id
                    JOIN df.source_discoveries d ON d.id=o.discovery_id
                    WHERE d.source_id=$1 AND o.schema_name='public' AND o.object_name='orders'
                    ORDER BY c.ordinal""",
                    pgid,
                )
                assert len(discovered_columns) == 3
                evidence = await tx.fetchrow(
                    """SELECT d.id,o.native_identity::text FROM df.source_discoveries d
                    JOIN df.source_objects o ON o.discovery_id=d.id
                    WHERE d.source_id=$1 AND d.status='succeeded' AND o.object_name='orders'""",
                    pgid,
                )
                assert evidence is not None and evidence["native_identity"] is not None
                discovery_id = evidence["id"]
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                    source_id,physical,owner_id)
                    VALUES($1,$2,'pg_customer_catalog','orders','federated','table',$3,$4::jsonb,$5)""",
                    direct,
                    tenant,
                    pgid,
                    json.dumps(
                        {
                            "schema": "public",
                            "table": "orders",
                            "config_version": 1,
                            "discovery_id": str(discovery_id),
                            "native_identity": json.loads(evidence["native_identity"]),
                        }
                    ),
                    owner.user_id,
                )
                await tx.execute(
                    """INSERT INTO df.dataset_columns(tenant_id,dataset_id,ordinal,name,
                    source_column,logical_type,engine_type)
                    VALUES($1,$2,1,'id','id','integer','INTEGER')""",
                    tenant,
                    direct,
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            direct_url = f"/api/v1/datasets/{direct}"
            dv = (await api.get(direct_url, headers=own)).json()
            good = await api.patch(
                direct_url, headers=own, json=stamp(dv) | {"label": "Real discovered orders"}
            )
            assert good.status_code == 200, good.text
            dc = await api.patch(
                direct_url + "/columns",
                headers=own,
                json=stamp(good.json()) | {"columns": [{"name": "id", "sensitivity": "masked"}]},
            )
            assert dc.status_code == 200, dc.text
            dv = (await api.get(direct_url, headers=own)).json()
            wrong = await api.patch(
                direct_url,
                headers=own,
                json=stamp(dv) | {"source_config_version": 2, "label": "Wrong"},
            )
            assert wrong.status_code == 409, wrong.text
            async with db.in_tenant(tenant) as tx:
                await tx.execute("UPDATE df.sources SET discovery_status='stale' WHERE id=$1", pgid)
            stale = await api.patch(direct_url, headers=own, json=stamp(dv) | {"label": "Stale"})
            assert stale.status_code == 409, stale.text

    run(with_db(migrated_db, body))
