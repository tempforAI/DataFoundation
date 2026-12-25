"""Actual PG/RLS/ASGI lineage component cases; source-only until test window."""

from __future__ import annotations

import json
from uuid import UUID, uuid4

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, load_settings
from datafoundation.policy.decision import PolicyError
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_lineage_graph_actual_acl_and_bounds(migrated_db: MetaDb) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )

    async def body(db: Database) -> None:
        tenant, other_tenant = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        member = await new_member(db, tenant)
        foreign = await new_member(db, other_tenant, identity="owner")
        sid, alt, visible, hidden, forged, fs, file_ds, fvid = [uuid4() for _ in range(8)]
        for tid in (tenant, other_tenant):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.feature_grants SET features=ARRAY['df.catalog.view'] "
                "WHERE role_key='member'"
            )
            for id_, key, kind in (
                (sid, "inventory", "postgresql"),
                (alt, "other", "postgresql"),
                (fs, "upload_source", "file"),
            ):
                await tx.execute(
                    """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                      VALUES($1,$2,$3,$3,$4,1,$5)""",
                    id_,
                    tenant,
                    key,
                    kind,
                    owner.user_id,
                )
            for id_, source, key in (
                (visible, sid, "orders"),
                (hidden, sid, "hidden_orders"),
                (forged, alt, "other_orders"),
            ):
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                      source_id,owner_id,label)
                      VALUES($1,$2,'inventory',$3,'federated','table',$4,$5,$3)""",
                    id_,
                    tenant,
                    key,
                    source,
                    owner.user_id,
                )
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                       logical_type,engine_type,sensitivity)
                       VALUES($1,$2,$3,1,'amount','string','VARCHAR','public')""",
                    uuid4(),
                    tenant,
                    id_,
                )
                # The forged edge has stored shape but incorrect actual d.source_id.
                await tx.execute(
                    """INSERT INTO df.lineage_edges(tenant_id,from_type,from_id,
                       to_type,to_id,via_type,via_id)
                       VALUES($1,'source',$2,'dataset',$3,'registration',$3)""",
                    tenant,
                    str(sid),
                    str(id_),
                )
            await tx.execute(
                """INSERT INTO df.file_versions(id,tenant_id,source_id,file_name,size_bytes,sha256,
                   format,status,uploaded_by,original_path)
                   VALUES($1,$2,$3,'synthetic.csv',32,$4,'csv','ready',$5,$6)""",
                fvid,
                tenant,
                fs,
                "0" * 64,
                owner.user_id,
                f"incoming/{tenant}/{fvid}.csv",
            )
            physical = {
                "file_version_id": str(fvid),
                "path": f"files/{tenant}/{fs}/{fvid}/file_rows.parquet",
            }
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,
                   origin,physical,owner_id)
                   VALUES($1,$2,'raw','file_rows','lake','file_snapshot','upload',$3::jsonb,$4)""",
                file_ds,
                tenant,
                json.dumps(physical),
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,logical_type,
                  engine_type,sensitivity)
                  VALUES($1,$2,$3,1,'amount','string','VARCHAR','public')""",
                uuid4(),
                tenant,
                file_ds,
            )
            await tx.execute(
                """INSERT INTO df.lineage_edges(tenant_id,from_type,from_id,
                       to_type,to_id,via_type,via_id)
                   VALUES($1,'source',$2,'dataset',$3,'upload',$4)""",
                tenant,
                str(fs),
                str(file_ds),
                str(fvid),
            )
            await tx.execute(
                """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,
                   resource_type,resource_ref,actions)
                   VALUES($1,'member',$2,'dataset',$3,ARRAY['discover'])""",
                tenant,
                str(member.user_id),
                str(visible),
            )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        app = create_app(settings, db, StaticReadiness())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.example.test"
        ) as api:

            def headers(token: str) -> dict[str, str]:
                return {"cookie": f"__Host-df_session={token}"}

            async def graph(
                token: str, kind: str, id_: UUID, direction: str = "both", depth: int = 2
            ) -> httpx.Response:
                return await api.get(
                    "/api/v1/lineage/graph",
                    headers=headers(token),
                    params={"node": f"{kind}:{id_}", "direction": direction, "depth": depth},
                )

            absent_source = await graph(member.token, "source", sid)
            nonexistent = await graph(member.token, "source", uuid4())
            assert absent_source.status_code == nonexistent.status_code == 404
            assert (
                absent_source.json()["error"]["code"]
                == nonexistent.json()["error"]["code"]
                == "resource_not_found"
            )
            dataset_graph = await graph(member.token, "dataset", visible, depth=10)
            assert dataset_graph.status_code == 200
            assert dataset_graph.json() == {
                "nodes": [
                    {
                        "type": "dataset",
                        "id": str(visible),
                        "name": "inventory.orders",
                        "label": "orders",
                    }
                ],
                "edges": [],
                "truncated": False,
                "hidden_count": 1,
            }
            assert str(sid) not in dataset_graph.text and str(hidden) not in dataset_graph.text
            assert (await graph(foreign.token, "dataset", visible)).status_code == 404
            assert (await graph(member.token, "metric", visible)).status_code == 404

            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                       resource_ref,actions)
                       VALUES($1,'member',$2,'source',$3,ARRAY['discover'])""",
                    tenant,
                    str(member.user_id),
                    str(sid),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            got = await graph(member.token, "source", sid, "down", 10)
            assert got.status_code == 200
            result = got.json()
            assert {x["id"] for x in result["nodes"]} == {str(sid), str(visible)}
            assert result["hidden_count"] == 1 and not result["truncated"]
            assert result["edges"] == [
                {
                    "from": f"source:{sid}",
                    "to": f"dataset:{visible}",
                    "via": {"type": "registration", "id": str(visible)},
                }
            ]
            assert str(hidden) not in got.text and "hidden_orders" not in got.text
            assert str(forged) not in got.text
            backwards = await graph(member.token, "dataset", visible, "both", 10)
            assert {n["id"] for n in backwards.json()["nodes"]} == {str(sid), str(visible)}
            assert backwards.json()["hidden_count"] == 0  # no sibling expansion through source
            assert (await graph(owner.token, "source", sid, "up")).json()["edges"] == []
            assert (await graph(owner.token, "source", sid, depth=11)).status_code == 422

            upload = await graph(owner.token, "dataset", file_ds, "up")
            assert upload.status_code == 200
            assert upload.json()["edges"] == [
                {
                    "from": f"source:{fs}",
                    "to": f"dataset:{file_ds}",
                    "via": {"type": "upload", "id": str(fvid)},
                }
            ]
            # Real stored metadata inconsistent with version must not yield an edge.
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.datasets SET physical=jsonb_set(physical,'{path}','\"wrong\"') "
                    "WHERE id=$1",
                    file_ds,
                )
            assert (await graph(owner.token, "dataset", file_ds, "up")).json()["edges"] == []

            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.feature_grants SET features=ARRAY[]::text[] WHERE role_key='member'"
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            assert (await graph(member.token, "dataset", visible)).status_code == 403

            async with db.in_tenant(tenant) as tx:
                # The actual indexed adjacency truncation is independent of
                # graph depth. No metadata or row result exceeds public caps.
                await tx.execute(
                    """WITH inserted AS (
                       INSERT INTO df.datasets(tenant_id,space,name,kind,origin,source_id,owner_id)
                       SELECT $1,'inventory','bounded_'||g,'federated','table',$2,$3
                       FROM generate_series(1,210) g RETURNING id
                     ) INSERT INTO df.lineage_edges(tenant_id,from_type,from_id,
                       to_type,to_id,via_type,via_id)
                       SELECT $1,'source',$2::text,'dataset',id::text,'registration',id::text
                       FROM inserted""",
                    tenant,
                    sid,
                    owner.user_id,
                )
            bounded = await graph(owner.token, "source", sid, "down", 10)
            assert bounded.status_code == 200
            result = bounded.json()
            assert len(result["nodes"]) == 128 and len(result["edges"]) == 127
            assert result["truncated"] is True and result["hidden_count"] == 0

        async with db.in_tenant(tenant) as tx:
            full = await load_snapshot_tx(tx, tenant, owner.user_id, "web")
            subset = await load_snapshot_tx(
                tx, tenant, owner.user_id, "web", dataset_ids=frozenset({visible})
            )
            empty = await load_snapshot_tx(
                tx, tenant, owner.user_id, "web", dataset_ids=frozenset()
            )
            assert full.principal == subset.principal == empty.principal
            assert full.grants == subset.grants == empty.grants
            assert subset.datasets == tuple(d for d in full.datasets if d.id == visible)
            assert not empty.datasets
            with pytest.raises(PolicyError):
                await load_snapshot_tx(
                    tx,
                    tenant,
                    owner.user_id,
                    "web",
                    dataset_ids=frozenset(uuid4() for _ in range(201)),
                )

    run(with_db(migrated_db, body))


def test_tenant_repeatable_read_actual_snapshot(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        source = uuid4()
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,owner_id,max_concurrency)
                   VALUES($1,$2,'test_source','old','file',$3,1)""",
                source,
                tenant,
                owner.user_id,
            )
        async with db.in_tenant(tenant, isolation="repeatable_read") as stable:
            assert await stable.fetchval("SHOW transaction_isolation") == "repeatable read"
            assert await stable.fetchval("SELECT name FROM df.sources WHERE id=$1", source) == "old"
            async with db.in_tenant(tenant) as writer:
                assert await writer.fetchval("SHOW transaction_isolation") == "read committed"
                await writer.execute("UPDATE df.sources SET name='new' WHERE id=$1", source)
            assert await stable.fetchval("SELECT name FROM df.sources WHERE id=$1", source) == "old"
        async with db.in_tenant(tenant) as check:
            assert await check.fetchval("SELECT name FROM df.sources WHERE id=$1", source) == "new"

    run(with_db(migrated_db, body))
