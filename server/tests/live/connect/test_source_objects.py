"""Actual PG catalog publication and source/dataset ACL-projected object listing."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.connect.source_object_routes import router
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
@pytest.mark.req("06:C-07")
def test_real_source_objects_current_acl_hidden_columns_and_pagination(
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

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant, other = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        visible = await new_member(db, tenant)
        hidden = await new_member(db, tenant)
        outsider = await new_member(db, other, identity="owner")
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        p = await resolve_session(db, owner.token)
        svc = service.SourceService(db, settings.master_key, policy)
        admin = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        try:
            await admin.execute("""
                COMMENT ON TABLE public.orders IS 'contains private_note';
                COMMENT ON COLUMN public.orders.note IS 'private secret note';
                CREATE VIEW public.orders_view AS SELECT id FROM public.orders
            """)
            assert config.username.startswith("reader_") and config.username[7:].isalnum()
            await admin.execute(f"GRANT SELECT ON public.orders_view TO {config.username}")  # noqa: S608
            source = await svc.create(
                p, DatabaseSource("orders", "Orders", "postgresql", config), password
            )
            assert (await svc.test(p, source.id)).ok
            await svc.enable(p, source.id)
            registry = Registry()
            register_discovery(registry, settings)
            entry = registry.get("source_discovery")
            assert entry is not None

            async def complete() -> dict[str, object]:
                job = await claim(db, ("source_discovery",), 2, "synthetic-object-list")
                assert job is not None
                result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        """UPDATE df.df_jobs SET status='done',finished_at=clock_timestamp(),
                        locked_by='',locked_until=NULL WHERE id=$1""",
                        job.id,
                    )
                assert result is not None
                return dict(result)

            assert (await complete())["truncated"] is False
            async with db.in_tenant(tenant) as tx:
                for person in (visible, hidden):
                    await tx.execute(
                        """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                        resource_ref,actions)
                        VALUES($1,'member',$2,'source',$3,ARRAY['discover'])""",
                        tenant,
                        str(person.user_id),
                        str(source.id),
                    )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            app = create_app(settings, db, StaticReadiness(), routers=(router,))
            path = f"/api/v1/sources/{source.id}/objects"
            owner_h = _headers(owner.token)
            visible_h = _headers(visible.token)
            hidden_h = _headers(hidden.token)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.example.test"
            ) as client:
                listing = await client.get(path, headers=owner_h, params={"include": "columns"})
                assert listing.status_code == 200
                payload = listing.json()
                assert payload["total"] == 2 and payload["discovery"]["truncated"] is False
                orders = next(item for item in payload["items"] if item["object_name"] == "orders")
                assert orders["primary_key"] == ["id"] and orders["row_estimate"] == 2
                assert [c["name"] for c in orders["columns"]] == ["id", "amount", "note"]
                assert orders["comment"] == "contains private_note"
                assert (
                    next(item for item in payload["items"] if item["object_name"] == "orders_view")[
                        "object_kind"
                    ]
                    == "view"
                )
                simple = await client.get(path, headers=visible_h, params={"limit": 1})
                assert simple.status_code == 200 and simple.json()["total"] == 2
                assert "columns" not in simple.json()["items"][0]
                assert simple.json()["items"][0]["comment"] == ""
                assert simple.json()["discovery"]["diff"] == {"complete": True}
                assert (await client.get(path, headers=_headers(outsider.token))).status_code == 404
                assert (
                    await client.get(path, headers=owner_h, params={"limit": 101})
                ).status_code == 422

                dataset, id_col, note_col, amount_col = (uuid4() for _ in range(4))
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
                    for idx, (cid, name, raw, logical, native, sensitivity) in enumerate(
                        (
                            (id_col, "id", "id", "integer", "INTEGER", "public"),
                            (note_col, "alias_private", "note", "string", "VARCHAR", "secret"),
                            (
                                amount_col,
                                "amount",
                                "amount",
                                "decimal(12,2)",
                                "DECIMAL(12,2)",
                                "masked",
                            ),
                        ),
                        1,
                    ):
                        await tx.execute(
                            """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,
                            name,source_column,logical_type,engine_type,sensitivity)
                            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                            cid,
                            tenant,
                            dataset,
                            idx,
                            name,
                            raw,
                            logical,
                            native,
                            sensitivity,
                        )
                    await tx.execute(
                        """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                        resource_ref,actions)
                        VALUES($1,'member',$2,'dataset',$3,ARRAY['discover'])""",
                        tenant,
                        str(visible.user_id),
                        str(dataset),
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                legacy = await client.get(path, headers=owner_h, params={"kind": "table"})
                assert legacy.status_code == 200 and legacy.json()["total"] == 0
                async with db.in_tenant(tenant) as tx:
                    identity = json.loads(
                        await tx.fetchval(
                            "SELECT native_identity::text FROM df.source_objects WHERE id=$1",
                            UUID(orders["id"]),
                        )
                    )
                bound = {
                    "schema": "public",
                    "table": "orders",
                    "config_version": 1,
                    "discovery_id": payload["discovery"]["id"],
                    "native_identity": identity,
                }
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                        dataset,
                        json.dumps(dict(bound, config_version=2)),
                    )
                stale = await client.get(path, headers=owner_h, params={"kind": "table"})
                assert stale.status_code == 200 and stale.json()["total"] == 0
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
                mismatch = await client.get(path, headers=owner_h, params={"kind": "table"})
                assert mismatch.status_code == 200 and mismatch.json()["total"] == 0
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                        dataset,
                        json.dumps(bound),
                    )
                projected = await client.get(
                    path, headers=visible_h, params={"include": "columns", "kind": "table"}
                )
                assert projected.status_code == 200
                data = projected.json()
                assert data["total"] == 1
                obj = data["items"][0]
                assert obj["registered_dataset_id"] == str(dataset)
                assert [c["name"] for c in obj["columns"]] == ["id", "amount"]
                assert [c["ordinal"] for c in obj["columns"]] == [1, 2]
                assert obj["primary_key"] == ["id"]
                assert "row_estimate" not in obj and "bytes_estimate" not in obj
                assert (
                    "private_note" not in projected.text and "alias_private" not in projected.text
                )
                manager = await client.get(
                    path, headers=owner_h, params={"include": "columns", "kind": "table"}
                )
                assert manager.status_code == 200
                assert [c["name"] for c in manager.json()["items"][0]["columns"]] == [
                    "id",
                    "amount",
                ]
                assert manager.json()["items"][0]["comment"] == ""
                hidden_result = await client.get(
                    path,
                    headers=hidden_h,
                    params={"q": "orders", "kind": "table", "include": "columns"},
                )
                assert hidden_result.status_code == 200 and hidden_result.json()["total"] == 0
                assert (
                    hidden_result.json()["items"] == [] and str(dataset) not in hidden_result.text
                )

                # Metadata listing does not connect to the source or read credentials.
                original_pin = vars(postgres)["pin_target"]

                async def never_pin(*args: object) -> object:
                    raise AssertionError("metadata listing tried external I/O")

                monkeypatch.setattr(postgres, "pin_target", never_pin)
                assert (await client.get(path, headers=owner_h)).status_code == 200
                monkeypatch.setattr(postgres, "pin_target", original_pin)

                # True source catalog truncated by 1001-column table. Latest
                # complete metadata cannot be silently substituted for partial.
                columns = ",".join(f"c{i} integer" for i in range(1001))
                await admin.execute(f"CREATE TABLE public.wide({columns})")  # noqa: S608
                await admin.execute(f"GRANT SELECT ON public.wide TO {config.username}")  # noqa: S608
                await svc.discover(p, source.id)
                assert (await complete())["truncated"] is True
                assert (await client.get(path, headers=owner_h)).status_code == 404
                await admin.execute("DROP TABLE public.wide")
                await svc.discover(p, source.id)
                assert (await complete())["truncated"] is False
                latest = await client.get(path, headers=owner_h, params={"kind": "table"})
                assert latest.status_code == 200 and latest.json()["total"] == 1
                assert latest.json()["items"][0]["registered_dataset_id"] == str(dataset)
                assert latest.json()["discovery"]["id"] != bound["discovery_id"]
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.sources SET config_version=config_version+1 WHERE id=$1",
                        source.id,
                    )
                assert (await client.get(path, headers=owner_h)).status_code == 404
        finally:
            await admin.close()

    run(with_db(migrated_db, body))
