"""Actual ASGI session, RLS, filtering and persisted chain check tests."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import pytest

from datafoundation.api.app import create_app
from datafoundation.api.audit_routes import router
from datafoundation.api.export_openapi import PAGE_ROUTERS
from datafoundation.audit.anchor import anchor_tenant, verify_tenant
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.support.apptest import Client, StaticReadiness
from tests.support.clock import FrozenClock
from tests.support.env import base_env
from tests.support.metadb import MetaDb
from tests.support.tenants import Member, new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_audit_real_tenants_filters_scope_and_integrity(migrated_db: MetaDb) -> None:
    loop = asyncio.new_event_loop()
    db = loop.run_until_complete(
        Database.open(migrated_db.app_secret, max_size=3, application_name="df-audit-test")
    )
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, DF_PUBLIC_URL="http://df.test"), Role.SERVER
    )
    app = create_app(settings, db, StaticReadiness(), routers=[*PAGE_ROUTERS, router])
    client = Client(app, loop)
    now = SYSTEM_CLOCK.now()
    at = now - timedelta(minutes=4)
    dataset, access_id, req, turn = uuid4(), uuid4(), uuid4(), uuid4()
    foreign_access, foreign_ds = uuid4(), uuid4()

    async def seed() -> tuple[Member, Member, Member, Member]:
        tenant, foreign = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        manager = await new_member(db, tenant)
        member = await new_member(db, tenant)
        outsider = await new_member(db, foreign, identity="owner")
        for t, d, a, u in (
            (tenant, dataset, access_id, owner),
            (foreign, foreign_ds, foreign_access, outsider),
        ):
            async with db.in_tenant(t) as tx:
                await tx.execute("UPDATE df.tenants SET org_authz_version=1 WHERE id=$1", t)
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                    VALUES($1,$2,'raw','orders','lake','ducklake','upload',$3)""",
                    d,
                    t,
                    u.user_id,
                )
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                    logical_type,engine_type,sensitivity)
                    VALUES($1,$2,$3,1,'code','string','VARCHAR','public')""",
                    uuid4(),
                    t,
                    d,
                )
                await tx.execute(
                    """INSERT INTO df.access_log(id,tenant_id,occurred_at,request_id,channel,origin,
                    principal_kind,principal_id,principal_name,status,agent_turn_id,sql_text,datasets,columns,
                    tool_arguments,row_filters,inherit,result_refs,metrics)
                    VALUES($1,$2,$3,$4,'sql','console','member',$5,'auditor','ok',$6,$7,$8::jsonb,$9::jsonb,
                    '{"secret":"RAW-PARAM"}',
                    '[{"dataset":"raw.orders","text":"按授权范围过滤","value":"HIDDEN-VALUE"}]',
                    '[{"dataset":"raw.orders","object":"equipment","mode":"set","size":2,"keys":["SECRET-KEY"]}]',
                    '["result.1"]','["metric_1"]')""",
                    a,
                    t,
                    at,
                    req,
                    str(u.user_id),
                    turn,
                    "SELECT code FROM raw.orders WHERE token='DO-NOT-PRINT'",
                    json.dumps([{"id": str(d), "name": "raw.orders", "secret": "NO"}]),
                    json.dumps(
                        [
                            {"dataset": "raw.orders", "column": "code", "rule": "mask"},
                            {"column": "HIDDEN-COLUMN", "rule": "hidden"},
                        ]
                    ),
                )
                await tx.execute(
                    """INSERT INTO df.audit_log(tenant_id,occurred_at,actor_kind,actor_id,action,
                    target_type,target_id,before,after,detail)
                    VALUES($1,$2,'member',$3,'dataset.update','dataset',$4,
                    '{"version":1,"password":"SECRET"}','{"version":2,"params":{"key":"RAW-PARAM"}}',
                    '{"status":"ok","token":"SECRET-KEY","raw":"RAW-PARAM"}')""",
                    t,
                    at,
                    str(u.user_id),
                    str(d),
                )
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,
                    resource_type,resource_ref,actions)
                VALUES($1,'member',$2,'dataset',$3,ARRAY['discover','manage'])""",
                tenant,
                str(manager.user_id),
                str(dataset),
            )
        return owner, manager, member, outsider

    try:
        owner, manager, member, outsider = client.run(seed())

        def auth(who: Member) -> dict[str, str]:
            return {"df_session": who.token}

        params = {"from": (at - timedelta(seconds=1)).isoformat(), "to": now.isoformat()}
        access, operations, integrity = (
            "/api/v1/audit/access",
            "/api/v1/audit/operations",
            "/api/v1/audit/integrity",
        )
        assert client.get(access, params=params).status_code == 401
        assert client.get(access, params=params, cookies=auth(member)).status_code == 403
        page = client.get(
            access,
            params={
                **params,
                "dataset_id": str(dataset),
                "request_id": str(req),
                "turn_id": str(turn),
            },
            cookies=auth(owner),
        )
        assert page.status_code == 200, page.text
        assert page.json()["total"] == 1
        assert page.json()["items"][0]["id"] == str(access_id)
        assert "sql_text" not in page.json()["items"][0]
        assert (
            client.get(
                access, params={**params, "dataset_id": str(foreign_ds)}, cookies=auth(owner)
            ).json()["total"]
            == 0
        )
        assert (
            client.get(
                access,
                params={**params, "from": (now - timedelta(days=32)).isoformat()},
                cookies=auth(owner),
            ).status_code
            == 400
        )
        assert (
            client.get(access, params={**params, "limit": 201}, cookies=auth(owner)).status_code
            == 422
        )
        detail = client.get(
            f"{access}/{access_id}", params={"at": at.isoformat()}, cookies=auth(owner)
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["columns"] == [
            {"dataset": "raw.orders", "column": "code", "rule": "mask"}
        ]
        assert "SELECT code FROM raw.orders" in detail.json()["sql_text"]
        for forbidden in (
            "DO-NOT-PRINT",
            "RAW-PARAM",
            "HIDDEN-COLUMN",
            "HIDDEN-VALUE",
            "SECRET-KEY",
            "tool_arguments",
            "rewritten_sql",
        ):
            assert forbidden not in detail.text
        assert client.get(f"{access}/{foreign_access}", cookies=auth(owner)).status_code == 404
        assert client.get(f"{access}/{access_id}", cookies=auth(outsider)).status_code == 404
        assert client.get(operations, params=params, cookies=auth(manager)).status_code == 403
        targeted = {**params, "target": f"dataset:{dataset}"}
        assert client.get(operations, params=targeted, cookies=auth(member)).status_code == 403
        scoped = client.get(operations, params=targeted, cookies=auth(manager))
        assert scoped.status_code == 200, scoped.text
        assert scoped.json()["total"] == 1 and scoped.json()["items"][0]["before"] is None
        ops = client.get(operations, params=params, cookies=auth(owner))
        assert ops.json()["items"][0]["before"] == {"version": 1}
        assert ops.json()["items"][0]["detail"] == {"status": "ok"}
        assert (
            client.get(
                operations,
                params={**params, "target": f"dataset:{foreign_ds}"},
                cookies=auth(manager),
            ).status_code
            == 403
        )
        assert client.get(integrity, cookies=auth(owner)).json()["latest_check"] is None
        assert client.get(integrity, cookies=auth(member)).status_code == 403
        later = FrozenClock(SYSTEM_CLOCK.now() + timedelta(minutes=2))
        op_anchor = client.run(anchor_tenant(db, owner.tenant_id, later, "operation"))
        assert op_anchor is not None
        client.run(verify_tenant(db, owner.tenant_id, later, log_kind="operation"))
        assert (
            client.get(integrity, cookies=auth(owner)).json()["latest_check"]["status"]
            == "unverified"
        )
        assert client.run(anchor_tenant(db, owner.tenant_id, later, "access")) is not None
        client.run(verify_tenant(db, owner.tenant_id, later, log_kind="access"))
        checked = client.get(integrity, cookies=auth(owner)).json()
        assert (
            checked["latest_check"]["status"] == "ok"
            and checked["latest_check"]["anchors_checked"] == 2
        )
        assert client.get(integrity, cookies=auth(outsider)).json()["latest_check"] is None
        # Actual privileged mutation of the isolated synthetic DB only, as in test_anchor.
        client.run(
            migrated_db.super_execute(
                "UPDATE df.audit_log SET target_name='forged' WHERE tenant_id=$1 AND seq=$2",
                owner.tenant_id,
                op_anchor.from_seq,
            )
        )
        client.run(verify_tenant(db, owner.tenant_id, later, log_kind="operation"))
        failed = client.get(integrity, cookies=auth(owner)).json()["latest_check"]
        assert failed["status"] == "mismatch" and failed["first_bad_anchor_id"] == str(op_anchor.id)
    finally:
        client.run(db.close())
        client.close()
