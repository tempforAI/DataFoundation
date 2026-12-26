"""Real tenant job and notification routes: own/global/cancel/strict projection."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.api.export_openapi import PAGE_ROUTERS
from datafoundation.api.work_routes import router
from datafoundation.config import Role, load_settings
from datafoundation.jobs.queue import claim, enqueue
from datafoundation.store import Database
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_jobs_and_notifications_actual_scope(migrated_db: MetaDb) -> None:
    settings = load_settings(base_env(db_url=migrated_db.app_dsn), Role.SERVER)

    async def body(db: Database) -> None:
        tenant, foreign = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        member = await new_member(db, tenant)
        neighbor = await new_member(db, tenant)
        manager = await new_member(db, tenant, roles=("jobs_admin",))
        other = await new_member(db, foreign, identity="owner")
        e = uuid4()
        source = uuid4()
        discovery = uuid4()
        action = uuid4()
        dataset = uuid4()
        for t in (tenant, foreign):
            async with db.in_tenant(t) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        async with db.in_tenant(tenant) as tx:
            job = await enqueue(
                tx,
                tenant_id=tenant,
                kind="export_run",
                target_id=e,
                requested_by=member.user_id,
                idempotency_key="export-fixture",
            )
            assert job is not None
            await tx.execute(
                """INSERT INTO df.exports(id,tenant_id,requested_by,kind,format,spec,job_id)
                VALUES($1,$2,$3,'query','csv','{}',$4)""",
                e,
                tenant,
                member.user_id,
                job,
            )
            catalog = await enqueue(
                tx,
                tenant_id=tenant,
                kind="ai_catalog",
                target_id=dataset,
                requested_by=member.user_id,
                idempotency_key="catalog-fixture",
            )
            act = await enqueue(
                tx,
                tenant_id=tenant,
                kind="action_execute",
                target_id=action,
                requested_by=member.user_id,
                idempotency_key="action-fixture",
            )
            nei = await enqueue(
                tx,
                tenant_id=tenant,
                kind="ai_catalog",
                requested_by=neighbor.user_id,
                idempotency_key="neighbor-fixture",
            )
            assert catalog and act and nei
            await tx.execute(
                """UPDATE df.df_jobs SET payload=$2::jsonb,result=$3::jsonb,
                progress=$4::jsonb,last_error='password=NO-LEAK' WHERE id=$1""",
                catalog,
                json.dumps({"secret": "NO-LEAK"}),
                json.dumps({"arbitrary": "NO-LEAK"}),
                json.dumps({"done": 1, "total": 3, "unit": "rows", "credential": "NO-LEAK"}),
            )
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,
                owner_id,discovery_status)
                VALUES($1,$2,'fixture','Fixture','postgresql',1,$3,'running')""",
                source,
                tenant,
                member.user_id,
            )
            discover = await enqueue(
                tx,
                tenant_id=tenant,
                kind="source_discovery",
                target_id=source,
                requested_by=member.user_id,
                idempotency_key="discover-fixture",
            )
            assert discover
            await tx.execute(
                """INSERT INTO df.source_discoveries(id,tenant_id,source_id,seq,
                config_version,job_id)
                VALUES($1,$2,$3,1,1,$4)""",
                discovery,
                tenant,
                source,
                discover,
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                VALUES($1,$2,'raw','items','lake','ducklake','upload',$3)""",
                dataset,
                tenant,
                member.user_id,
            )
            await tx.execute(
                """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                logical_type,engine_type,sensitivity)
                VALUES($1,$2,$3,1,'code','string','VARCHAR','public')""",
                uuid4(),
                tenant,
                dataset,
            )
            await tx.execute(
                "INSERT INTO df.feature_grants(tenant_id,role_key,features) "
                "VALUES($1,'jobs_admin',ARRAY['df.settings.manage'])",
                tenant,
            )
            await tx.execute(
                "UPDATE df.feature_grants SET features=ARRAY['df.catalog.view'] "
                "WHERE role_key='member'"
            )
            await tx.execute(
                """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,
                resource_type,resource_ref,actions)
                VALUES($1,'member',$2,'dataset',$3,ARRAY['discover'])""",
                tenant,
                str(member.user_id),
                str(dataset),
            )
            n1, n2, n3 = uuid4(), uuid4(), uuid4()
            await tx.execute(
                """INSERT INTO df.notifications(id,tenant_id,user_id,kind,title,body,link,
                ref_type,ref_id)
                VALUES($1,$4,$5,'schema_drift','变化','token=NO-LEAK','/app/evil','dataset',$7),
                ($2,$4,$5,'system','提示','正文','/app/evil','',''),
                ($3,$4,$6,'system','邻居','秘密','','','')""",
                n1,
                n2,
                n3,
                tenant,
                member.user_id,
                neighbor.user_id,
                str(dataset),
            )
        async with db.in_tenant(foreign) as tx:
            foreign_job = await enqueue(
                tx,
                tenant_id=foreign,
                kind="ai_catalog",
                requested_by=other.user_id,
                idempotency_key="foreign-fixture",
            )
            foreign_note = uuid4()
            await tx.execute(
                "INSERT INTO df.notifications(id,tenant_id,user_id,kind,title) "
                "VALUES($1,$2,$3,'system','他租户')",
                foreign_note,
                foreign,
                other.user_id,
            )
        app = create_app(settings, db, StaticReadiness(), routers=[*PAGE_ROUTERS, router])

        def headers(token: str) -> dict[str, str]:
            return {
                "cookie": f"__Host-df_session={token}; __Host-df_csrf=csrf",
                "x-csrf-token": "csrf",
            }

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:
            jobs = "/api/v1/jobs"
            notes = "/api/v1/notifications"
            assert (await client.get(jobs)).status_code == 401
            mine = await client.get(jobs, headers=headers(member.token))
            assert mine.status_code == 200, mine.text
            assert mine.json()["total"] == 4 and all(
                x["requested_by"] == str(member.user_id) for x in mine.json()["items"]
            )
            assert (
                "NO-LEAK" not in mine.text
                and "payload" not in mine.text
                and "arbitrary" not in mine.text
            )
            assert (
                await client.get(jobs + "?mine=false", headers=headers(member.token))
            ).status_code == 403
            assert (await client.get(jobs + "?mine=false", headers=headers(owner.token))).json()[
                "total"
            ] == 5
            assert (await client.get(jobs, headers=headers(manager.token))).json()["total"] == 0
            assert (await client.get(jobs + "?mine=false", headers=headers(manager.token))).json()[
                "total"
            ] == 5
            assert (
                await client.post(f"{jobs}/{nei}/cancel", headers=headers(manager.token))
            ).status_code == 200
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.feature_grants SET features='{}' WHERE role_key='jobs_admin'"
                )
            assert (
                await client.get(jobs + "?mine=false", headers=headers(manager.token))
            ).status_code == 403
            assert (
                await client.get(f"{jobs}/{nei}", headers=headers(member.token))
            ).status_code == 404
            assert (
                await client.get(f"{jobs}/{foreign_job}", headers=headers(owner.token))
            ).status_code == 404
            data = (await client.get(f"{jobs}/{catalog}", headers=headers(member.token))).json()
            assert data["progress"] == {"done": 1, "total": 3, "unit": "rows"}
            assert data["result_link"] == f"/app/datasets/{dataset}"
            assert (
                await client.post(f"{jobs}/{act}/cancel", headers=headers(member.token))
            ).status_code == 409
            assert (
                await client.post(f"{jobs}/{nei}/cancel", headers=headers(member.token))
            ).status_code == 404
            # Real running export cancellation; actual lease invalidation and companion closure.
            running = await claim(db, ("export_run",), 2, "synthetic-worker")
            assert running and running.id == job
            canceled = await client.post(f"{jobs}/{job}/cancel", headers=headers(member.token))
            assert canceled.status_code == 200, canceled.text
            assert (
                canceled.json()["status"] == "canceled" and canceled.json()["cancelable"] is False
            )
            assert (
                await client.post(f"{jobs}/{job}/cancel", headers=headers(member.token))
            ).status_code == 409
            assert (
                await client.post(f"{jobs}/{discover}/cancel", headers=headers(member.token))
            ).status_code == 200
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval("SELECT status FROM df.exports WHERE id=$1", e) == "canceled"
                )
                assert (
                    await tx.fetchval(
                        "SELECT status FROM df.source_discoveries WHERE id=$1", discovery
                    )
                    == "failed"
                )
                assert (
                    await tx.fetchval("SELECT discovery_status FROM df.sources WHERE id=$1", source)
                    == "failed"
                )
            page = await client.get(notes, headers=headers(member.token))
            assert page.status_code == 200, page.text
            assert page.json()["total"] == 2 and page.json()["unread_count"] == 2
            assert "NO-LEAK" not in page.text and "/app/evil" not in page.text
            item = next(x for x in page.json()["items"] if x["id"] == str(n1))
            assert item["link"] == f"/app/datasets/{dataset}"
            assert (
                await client.post(
                    notes + "/read",
                    headers=headers(member.token),
                    json={"all": True, "ids": [str(n1)]},
                )
            ).status_code == 422
            assert (
                await client.post(
                    notes + "/read", headers=headers(member.token), json={"all": "true"}
                )
            ).status_code == 422
            assert (
                await client.post(
                    notes + "/read",
                    headers={"cookie": headers(member.token)["cookie"]},
                    json={"all": True},
                )
            ).status_code == 403
            assert (
                await client.post(
                    notes + "/read",
                    headers=headers(member.token),
                    json={"ids": [str(n1), str(n3), str(foreign_note)]},
                )
            ).status_code == 204
            assert (
                await client.post(
                    notes + "/read", headers=headers(member.token), json={"ids": None, "all": True}
                )
            ).status_code == 422
            unread = (
                await client.get(notes + "?unread=true", headers=headers(member.token))
            ).json()
            assert unread["total"] == 1 and unread["unread_count"] == 1
            assert (await client.get(notes, headers=headers(neighbor.token))).json()[
                "unread_count"
            ] == 1
            assert (await client.get(notes, headers=headers(other.token))).json()[
                "unread_count"
            ] == 1
            assert (
                await client.post(
                    notes + "/read", headers=headers(member.token), json={"all": True}
                )
            ).status_code == 204
            assert (await client.get(notes, headers=headers(member.token))).json()[
                "unread_count"
            ] == 0

    run(with_db(migrated_db, body))
