import asyncio
from typing import Any
from uuid import uuid4

import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.support.apptest import Client, StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb
from tests.support.tenants import Member, new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def _auth(member: Member, csrf: bool = True) -> dict[str, Any]:
    cookies = {"df_session": member.token}
    headers = {}
    if csrf:
        cookies["df_csrf"] = "synthetic-csrf"
        headers["X-CSRF-Token"] = "synthetic-csrf"
    return {"cookies": cookies, "headers": headers}


def test_policy_real_app_principal_csrf_and_rls(migrated_db: MetaDb) -> None:
    loop = asyncio.new_event_loop()
    db = loop.run_until_complete(
        Database.open(migrated_db.app_secret, max_size=3, application_name="df-test-policy")
    )
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, DF_PUBLIC_URL="http://df.test"), Role.SERVER
    )
    app = create_app(settings, db, StaticReadiness())
    client = Client(app, loop)

    async def seed() -> tuple[Member, Member, Member]:
        tenant, other = await new_tenant(db), await new_tenant(db)
        owner, member, outsider = (
            await new_member(db, tenant, identity="owner"),
            (await new_member(db, tenant)),
            await new_member(db, other, identity="owner"),
        )
        for t in (tenant, other):
            async with db.in_tenant(t) as tx:
                await tx.execute("UPDATE df.tenants SET org_authz_version=1")
        async with db.in_tenant(tenant) as tx:
            ds, col, secret = uuid4(), uuid4(), uuid4()
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                   VALUES($1,$2,'raw','items','lake','ducklake','upload',$3)""",
                ds,
                tenant,
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                   logical_type,engine_type,sensitivity)
                   VALUES($1,$2,$3,1,'region','string','VARCHAR','public'),
                         ($4,$2,$3,2,'secret','string','VARCHAR','secret')""",
                col,
                tenant,
                ds,
                secret,
            )
        return owner, member, outsider

    try:
        assert client.get("/api/v1/permission-catalog").status_code == 401
        owner, member, outsider = client.run(seed())
        assert len(client.get("/api/v1/permission-catalog", **_auth(member)).json()["items"]) == 16
        body = {
            "subject": {"type": "member", "ref": str(member.user_id)},
            "resource": {"type": "dataset", "ref": "raw.items"},
            "actions": ["query"],
            "row_filter": {"col": "region", "op": "eq", "value": "east"},
            "column_rules": {"secret": "hidden"},
        }
        assert client.post("/api/v1/grants", json=body, **_auth(owner, False)).status_code == 403
        assert client.post("/api/v1/grants", json=body, **_auth(member)).status_code == 403
        created = client.post("/api/v1/grants", json=body, **_auth(owner))
        assert created.status_code == 201, created.text
        g = created.json()
        assert g["row_filter"]["col"] == "region" and g["version"] == 1
        gid = g["id"]
        assert client.get(f"/api/v1/grants/{gid}", **_auth(outsider)).status_code == 404
        assert client.get("/api/v1/grants", **_auth(member)).status_code == 403
        assert (
            client.get(
                "/api/v1/grants?resource_type=dataset&resource_ref=raw.items", **_auth(owner)
            ).json()["total"]
            >= 1
        )
        assert client.post(
            "/api/v1/me/permissions/explain", json={"dataset": "raw.items"}, **_auth(member)
        ).json()["columns"] == [{"name": "region", "rule": "visible"}]
        assert (
            "secret"
            not in client.post(
                "/api/v1/me/permissions/explain", json={"dataset": "raw.items"}, **_auth(member)
            ).text
        )
        mine = client.get("/api/v1/me/permissions", **_auth(member)).json()
        assert mine["datasets"]["total"] == 1
        explain = {
            "subject": {"type": "member", "id": str(member.user_id)},
            "resource": {"type": "dataset", "name": "raw.items"},
        }
        assert (
            client.post("/api/v1/policy/explain", json=explain, **_auth(member)).status_code == 403
        )
        audited = client.post("/api/v1/policy/explain", json=explain, **_auth(owner))
        assert audited.status_code == 200, audited.text
        assert audited.json()["allowed"] is True
        assert (
            client.request(
                "PUT", f"/api/v1/grants/{gid}", json=body | {"version": 1}, **_auth(owner)
            ).status_code
            == 200
        )
        assert client.delete(f"/api/v1/grants/{gid}?version=1", **_auth(owner)).status_code == 409
        assert client.delete(f"/api/v1/grants/{gid}?version=2", **_auth(owner)).status_code == 204
        assert (
            client.post(
                "/api/v1/me/permissions/explain", json={"dataset": "raw.items"}, **_auth(member)
            ).status_code
            == 404
        )
        # Attribute source, values and derived constraints are checked in real DB.
        attr = client.post(
            "/api/v1/user-attributes",
            json={"key": "zone", "label": "Zone", "value_type": "string", "source": "manual"},
            **_auth(owner),
        )
        assert attr.status_code == 201, attr.text
        aid = attr.json()["id"]
        assert (
            client.request(
                "PUT",
                f"/api/v1/user-attributes/{aid}/values/{member.user_id}",
                json={"value_list": ["east"]},
                **_auth(owner),
            ).status_code
            == 200
        )
        values = client.get(f"/api/v1/user-attributes/{aid}/values", **_auth(owner))
        assert values.status_code == 200
        assert client.get("/api/v1/user-attributes", **_auth(owner)).json()["total"] == 1
        assert (
            client.request(
                "PATCH", f"/api/v1/user-attributes/{aid}", json={"label": "Area"}, **_auth(owner)
            ).status_code
            == 200
        )
        assert client.delete(f"/api/v1/user-attributes/{aid}", **_auth(owner)).status_code == 204
        assert client.get("/api/v1/feature-grants", **_auth(owner)).status_code == 200
        updated = client.request(
            "PUT",
            "/api/v1/feature-grants/member",
            json={"features": ["df.catalog.view"]},
            **_auth(owner),
        )
        assert updated.status_code == 200

        # If pairing is revoked, web session credential alone cannot retain access.
        async def unpair() -> None:
            async with db.platform() as tx:
                await tx.execute("UPDATE df.zens_link SET state='unpaired' WHERE id=1")

        client.run(unpair())
        assert client.get("/api/v1/grants", **_auth(owner)).status_code == 401
    finally:
        client.run(db.close())
        client.close()
