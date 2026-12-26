"""Real metadata RLS and fresh policy across generic catalog projections."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, load_settings
from datafoundation.connect.catalog_routes import router
from datafoundation.connect.http.dataset_routes import router as details
from datafoundation.policy.decision import PolicyError, decide
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("12:12-04")
def test_catalog_acl_and_drift_projection(migrated_db: MetaDb) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )

    async def body(db: Database) -> None:
        tenant, foreign = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        member = await new_member(db, tenant)
        manager = await new_member(db, tenant)
        outsider = await new_member(db, foreign, identity="owner")
        sid, ds, hidden_ds, public, secret, removed, system = [uuid4() for _ in range(7)]
        aid = uuid4()
        for tid in (tenant, foreign):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        drift = {
            "reason": "source_schema_changed",
            "discovery_id": str(uuid4()),
            "table_removed": False,
            "primary_key_changed": True,
            "columns_added": True,
            "removed_column_ids": [str(removed)],
            "changed_type_column_ids": [str(public), str(secret), str(removed), str(system)],
            "raw_source_name": "secret_legacy",
            "raw_type": "private_type",
        }
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.feature_grants SET "
                "features=ARRAY['df.catalog.view','df.dataset.manage'] "
                "WHERE role_key='member'"
            )
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
               VALUES($1,$2,'inventory','Private upstream name','postgresql',2,$3)""",
                sid,
                tenant,
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,source_id,owner_id,
               primary_key,required_filters,row_estimate,schema_drift,label)
               VALUES($1,$2,'inventory','orders','federated','table',$3,$4,
                 ARRAY['amount','hidden_pin','removed_pin'],ARRAY['hidden_pin'],10000000,$5::jsonb,'Orders')""",
                ds,
                tenant,
                sid,
                owner.user_id,
                json.dumps(drift),
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                source_id,owner_id,label)
                VALUES($1,$2,'inventory','hidden_object','federated','table',
                $3,$4,'Hidden object')""",
                hidden_ds,
                tenant,
                sid,
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                logical_type,engine_type,
                sensitivity,removed_at,is_system)
                VALUES($1,$2,$3,1,'amount','string','VARCHAR','public',NULL,false),
                ($4,$2,$3,2,'hidden_pin','string','VARCHAR','secret',NULL,false),
                ($5,$2,$3,3,'removed_pin','string','VARCHAR','public',clock_timestamp(),false),
                ($6,$2,$3,4,'_df_internal','string','VARCHAR','public',NULL,true)""",
                public,
                tenant,
                ds,
                secret,
                removed,
                system,
            )
            await tx.execute(
                """INSERT INTO df.dataset_columns(tenant_id,dataset_id,ordinal,name,
                logical_type,engine_type)
                VALUES($1,$2,1,'id','string','VARCHAR')""",
                tenant,
                hidden_ds,
            )
            await tx.execute(
                """INSERT INTO df.actions(id,tenant_id,key,name,description,source_id,
                target,params_schema,confirm_template,owner_id)
                VALUES($1,$2,'inventory_action','Inventory action','Synthetic inventory action',$3,
                '{"kind":"http"}','{}','Confirm fixture',$4)""",
                aid,
                tenant,
                sid,
                owner.user_id,
            )
            for who, actions, row_filter in (
                (
                    member,
                    ["query", "discover"],
                    json.dumps({"col": str(public), "op": "eq", "value": "east"}),
                ),
                (manager, ["manage", "discover"], None),
            ):
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions,row_filter,column_rules)
                    VALUES($1,'member',$2,'dataset',$3,$4,$5::jsonb,$6::jsonb)""",
                    tenant,
                    str(who.user_id),
                    str(ds),
                    actions,
                    row_filter,
                    json.dumps({str(secret): "hidden"}),
                )
            await tx.execute(
                """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                resource_ref,actions)
                VALUES($1,'member',$2,'action',$3,ARRAY['discover'])""",
                tenant,
                str(manager.user_id),
                str(aid),
            )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        app = create_app(settings, db, StaticReadiness(), routers=[router, details])

        def headers(token: str) -> dict[str, str]:
            return {"cookie": f"__Host-df_session={token}"}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as api:
            url = f"/api/v1/datasets/{ds}"
            assert (await api.get(url, headers=headers(outsider.token))).status_code == 404
            assert (
                await api.get(f"/api/v1/datasets/{hidden_ds}", headers=headers(member.token))
            ).status_code == 404
            response = await api.get(url, headers=headers(member.token))
            assert response.status_code == 200, response.text
            value = response.json()
            assert value["schema_drift"] == {"reason": "schema_changed"}
            assert (
                value["source"] is None
                and value["row_estimate"] is None
                and not value["large_table"]
            )
            assert value["primary_key"] == ["amount"] and value["required_filters"] == []
            assert [c["name"] for c in value["columns"]] == ["amount"]
            assert all(
                s not in response.text
                for s in (
                    "hidden_pin",
                    "removed_pin",
                    "secret_legacy",
                    "private_type",
                    "Private upstream name",
                    "_df_internal",
                )
            )
            managed = await api.get(url, headers=headers(manager.token))
            assert managed.status_code == 200, managed.text
            assert managed.json()["schema_drift"] == {
                "reason": "source_schema_changed",
                "visible_changed_columns": ["amount"],
            }
            assert "hidden_pin" not in managed.text and "removed_pin" not in managed.text
            own = await api.get(url, headers=headers(owner.token))
            assert own.status_code == 200, own.text
            assert own.json()["source"]["id"] == str(sid)
            assert own.json()["row_estimate"] == 10000000 and own.json()["large_table"]
            assert "removed_pin" not in own.text and "_df_internal" not in own.text
            assert "retire" not in own.json()["my_actions"]
            owner_tree = await api.get("/api/v1/catalog/tree", headers=headers(owner.token))
            assert owner_tree.status_code == 200, owner_tree.text
            assert not next(
                d["queryable"]
                for space in owner_tree.json()["spaces"]
                for d in space["datasets"]
                if d["id"] == str(ds)
            )
            # Metadata visibility is not a new execution policy.
            async with db.in_tenant(tenant) as tx:
                snap = await load_snapshot_tx(tx, tenant, owner.user_id, "web")
                original = next(d for d in snap.datasets if d.id == ds)
                assert any(c.is_system and c.name == "_df_internal" for c in original.columns)
                when = await tx.fetchval("SELECT clock_timestamp()")
                with pytest.raises(PolicyError, match="native system shape unavailable"):
                    decide(snap.principal, original, "query", snap.grants, when)
            items = await api.get("/api/v1/datasets?limit=1", headers=headers(member.token))
            assert items.status_code == 200, items.text
            assert items.json()["total"] == 1 and items.json()["items"][0]["id"] == str(ds)
            tree = await api.get("/api/v1/catalog/tree", headers=headers(member.token))
            assert tree.status_code == 200, tree.text
            assert tree.json()["spaces"][0]["datasets"] == [
                {
                    "id": str(ds),
                    "name": "orders",
                    "label": "Orders",
                    "kind": "federated",
                    "queryable": False,
                    "api_only": False,
                }
            ]
            for who, count in ((member, 1), (manager, 2), (outsider, 0)):
                search = await api.get(
                    "/api/v1/catalog/search?q=inventory&kinds=dataset,action",
                    headers=headers(who.token),
                )
                assert search.status_code == 200, search.text
                assert search.json()["total"] == count and "hidden_object" not in search.text
            # Feature revocation removes management details even with a live grant.
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.feature_grants SET "
                    "features=ARRAY['df.catalog.view'] "
                    "WHERE role_key='member'"
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            no_feature = await api.get(url, headers=headers(manager.token))
            assert no_feature.status_code == 200, no_feature.text
            assert no_feature.json()["schema_drift"] == {"reason": "schema_changed"}
            assert "manage" not in no_feature.json()["my_actions"]
            # Policy revocation immediately denies subsequent detail and listing.
            async with db.in_tenant(tenant) as tx:
                await tx.execute("DELETE FROM df.grants WHERE subject_ref=$1", str(manager.user_id))
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            assert (await api.get(url, headers=headers(manager.token))).status_code == 404

    run(with_db(migrated_db, body))
