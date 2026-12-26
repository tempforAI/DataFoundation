"""Actual queued catalog job, tenant policy auto-raise and explicit suggestion review."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any
from uuid import uuid4

import httpx
import pytest

from datafoundation.ai.catalog_routes import router
from datafoundation.ai.catalog_service import CatalogService, register_catalog
from datafoundation.ai.fake.provider import FakeProvider
from datafoundation.ai.gateway import Gateway, ProviderReply
from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, load_settings
from datafoundation.jobs.errors import JobNotNeeded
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
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("10:10-20")
def test_real_catalog_job_and_review(migrated_db: MetaDb) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )

    async def body(db: Database) -> None:
        tenant, other = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        member = await new_member(db, tenant)
        outsider = await new_member(db, other, identity="owner")
        dataset = uuid4()
        cols = {name: uuid4() for name in ("password", "phone", "status")}
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
                await tx.execute(
                    "INSERT INTO df.ai_settings(tenant_id) VALUES($1) ON CONFLICT DO NOTHING", tid
                )
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                VALUES($1,$2,'raw','orders','lake','file_snapshot','upload',$3)""",
                dataset,
                tenant,
                owner.user_id,
            )
            for i, (name, cid) in enumerate(cols.items(), 1):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,
                    name,logical_type,engine_type)
                   VALUES($1,$2,$3,$4,$5,'string','VARCHAR')""",
                    cid,
                    tenant,
                    dataset,
                    i,
                    name,
                )
        gateway = Gateway(db, FakeProvider())
        registry = Registry()
        register_catalog(registry, gateway)
        app = create_app(settings, db, StaticReadiness(), routers=[router])
        app.state.ai_catalog_available = True

        def headers(token: str, csrf: bool = True) -> dict[str, str]:
            h = {"cookie": f"__Host-df_session={token}; __Host-df_csrf=csrf"}
            if csrf:
                h["x-csrf-token"] = "csrf"
            return h

        own = headers(owner.token)
        foreign_headers = headers(outsider.token)
        path = "/api/v1/catalog/datasets/raw.orders/ai-describe"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as api:
            assert (await api.post(path)).status_code == 401
            assert (await api.post(path, headers=headers(owner.token, False))).status_code == 403
            assert (await api.post(path, headers=foreign_headers)).status_code == 404
            assert (await api.post(path, headers=headers(member.token))).status_code == 404
            queued = await api.post(path, headers=own)
            assert queued.status_code == 202, queued.text
            repeated = await api.post(path, headers=own)
            assert repeated.status_code == 202 and repeated.json() == queued.json()
            job = await claim(db, ("ai_catalog",), 2, "fixture-catalog")
            assert job is not None and str(job.id) == queued.json()["job_id"]
            handler = registry.get("ai_catalog")
            assert handler is not None
            ctx = JobContext(db, job, SYSTEM_CLOCK)
            result = await handler.handler(ctx)
            assert result and result["catalogued"] == 3 and result["raised"] == 2
            assert (await handler.handler(ctx)) == {"catalogued": 0, "suggestions": 0}
            async with db.in_tenant(tenant) as tx:
                rows = await tx.fetch(
                    "SELECT name,sensitivity,sensitivity_auto_raised,suspected_credential,label "
                    "FROM df.dataset_columns WHERE dataset_id=$1",
                    dataset,
                )
                values = {r["name"]: r for r in rows}
                assert (
                    values["password"]["sensitivity"] == "secret"
                    and values["password"]["suspected_credential"]
                )
                assert (
                    values["phone"]["sensitivity"] == "masked"
                    and values["phone"]["sensitivity_auto_raised"]
                )
                assert all(r["label"] == "" for r in rows)
                snap = await load_snapshot_tx(tx, tenant, owner.user_id, "agent")
                ds = next(ds for ds in snap.datasets if ds.id == dataset)
                decision = decide(
                    snap.principal,
                    ds,
                    "query",
                    snap.grants,
                    await tx.fetchval("SELECT clock_timestamp()"),
                )
                assert decision.cols[cols["password"]] == ColumnRule.HIDDEN
                assert decision.cols[cols["phone"]] == ColumnRule.MASK
                assert await tx.fetchval("SELECT count(*) FROM df.ai_usage WHERE outcome='ok'") == 1
                assert await finish(tx, job, "done", result=result)
            listing = await api.get("/api/v1/catalog/suggestions", headers=own)
            assert listing.status_code == 200, listing.text
            items = listing.json()["items"]
            assert items
            other_listing = await api.get("/api/v1/catalog/suggestions", headers=foreign_headers)
            assert other_listing.status_code == 200 and other_listing.json()["total"] == 0
            label = next(x for x in items if x["column_name"] == "phone" and x["field"] == "label")
            base = f"/api/v1/catalog/suggestions/{label['id']}"
            assert (
                await api.post(base + "/accept", headers=foreign_headers, json={})
            ).status_code == 404
            approved = await api.post(base + "/accept", headers=own, json={"value": "联系电话"})
            assert approved.status_code == 200 and approved.json()["status"] == "accepted", (
                approved.text
            )
            assert (await api.post(base + "/accept", headers=own, json={})).status_code == 404
            discard = next(
                x for x in items if x["column_name"] == "phone" and x["field"] == "description"
            )
            rejected = await api.post(
                f"/api/v1/catalog/suggestions/{discard['id']}/reject", headers=own
            )
            assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
            stale = next(x for x in items if x["column_name"] == "status" and x["field"] == "label")
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.dataset_columns SET label='new human label' WHERE id=$1",
                    cols["status"],
                )
            assert (
                await api.post(
                    f"/api/v1/catalog/suggestions/{stale['id']}/accept", headers=own, json={}
                )
            ).status_code == 404

            # Explicit synthetic provider attempts a rule downgrade and raises a
            # previously internal field. Actual gateway, job, DB and policy
            # apply the only-upward result, no paid model call.
            class Proposed(FakeProvider):
                async def complete(self, *args: Any, **kwargs: Any) -> ProviderReply:
                    reply = await super().complete(*args, **kwargs)
                    output = json.loads(reply.text)
                    for c in output["columns"]:
                        c["sensitivity"] = "secret" if c["name"] == "status" else "public"
                    raw = json.dumps(output, ensure_ascii=False)
                    return replace(reply, text=raw, output_tokens=(len(raw) + 1) // 2)

            model_registry = Registry()
            register_catalog(model_registry, Gateway(db, Proposed()))
            next_job = await CatalogService(db).enqueue(
                await resolve_session(db, owner.token), "raw.orders", uuid4()
            )
            claimed = await claim(db, ("ai_catalog",), 2, "fixture-model")
            assert claimed is not None and claimed.id == next_job
            model_handler = model_registry.get("ai_catalog")
            assert model_handler is not None
            result2 = await model_handler.handler(JobContext(db, claimed, SYSTEM_CLOCK))
            assert result2 and result2["raised"] == 1
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT sensitivity FROM df.dataset_columns WHERE id=$1", cols["password"]
                    )
                    == "secret"
                )
                assert (
                    await tx.fetchval(
                        "SELECT sensitivity FROM df.dataset_columns WHERE id=$1", cols["phone"]
                    )
                    == "masked"
                )
                assert (
                    await tx.fetchval(
                        "SELECT sensitivity FROM df.dataset_columns WHERE id=$1", cols["status"]
                    )
                    == "secret"
                )
                snap = await load_snapshot_tx(tx, tenant, owner.user_id, "agent")
                ds = next(ds for ds in snap.datasets if ds.id == dataset)
                verdict = decide(
                    snap.principal,
                    ds,
                    "query",
                    snap.grants,
                    await tx.fetchval("SELECT clock_timestamp()"),
                )
                assert verdict.cols[cols["status"]] == ColumnRule.HIDDEN
                assert await finish(tx, claimed, "done", result=result2)
            # Actual revocation before execution: job must not use stale enqueuer authority.
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions,column_default)
                    VALUES($1,'member',$2,'dataset',$3,ARRAY['manage','query'],'visible')""",
                    tenant,
                    str(member.user_id),
                    str(dataset),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            member_principal = await resolve_session(db, member.token)
            service = CatalogService(db, gateway)
            pending = await service.enqueue(member_principal, "raw.orders", uuid4())
            revoked_job = await claim(db, ("ai_catalog",), 2, "fixture-catalog")
            assert revoked_job is not None and revoked_job.id == pending
            async with db.in_tenant(tenant) as tx:
                await tx.execute("DELETE FROM df.grants WHERE subject_ref=$1", str(member.user_id))
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            with pytest.raises(JobNotNeeded):
                await handler.handler(JobContext(db, revoked_job, SYSTEM_CLOCK))

    run(with_db(migrated_db, body))
