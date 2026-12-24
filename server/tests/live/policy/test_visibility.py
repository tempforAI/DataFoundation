"""True PG + principal ASGI -> real bridge visibility protocol, synthetic ZenS transport."""

import asyncio
from uuid import uuid4

import pytest

from datafoundation.api.app import create_app
from datafoundation.bridge.runtime import BridgeRuntime
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.bridge.test_pairing_runtime import paired_fixture
from tests.bridge.test_policy_visibility import VisibilityWire
from tests.live.policy.test_routes import _auth
from tests.support.apptest import Client, StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb
from tests.support.tenants import Member, new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_live_policy_visibility_binding_and_redaction(migrated_db: MetaDb) -> None:
    loop = asyncio.new_event_loop()
    db = loop.run_until_complete(
        Database.open(migrated_db.app_secret, max_size=3, application_name="df-test-policy-visible")
    )
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, DF_PUBLIC_URL="http://df.test"), Role.SERVER
    )
    app = create_app(settings, db, StaticReadiness())
    client = Client(app, loop)
    wire = VisibilityWire()
    clock = [0.0]
    service = BridgeRuntime(
        db,
        settings,
        app,
        paired_fixture(wire.setup, wire.setup.client),
        visibility_now=lambda: clock[0],
    )

    async def seed() -> tuple[Member, Member, Member]:
        tenant, other = await new_tenant(db), await new_tenant(db)
        owner, member = await new_member(db, tenant, identity="owner"), await new_member(db, tenant)
        outsider = await new_member(db, other, identity="owner")
        for t in (tenant, other):
            async with db.in_tenant(t) as tx:
                await tx.execute("UPDATE df.tenants SET org_authz_version=4")
                await tx.execute("UPDATE df.org_snapshots SET authz_version=4")
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.zens_installations SET scopes=ARRAY['authz.check']")
            installation = await tx.fetchrow(
                "SELECT installation_id,service_account_id FROM df.zens_installations"
            )
            assert installation
            s = wire.setup
            s.tenant, s.user = str(tenant), str(member.user_id)
            s.install, s.account = (
                str(installation["installation_id"]),
                str(installation["service_account_id"]),
            )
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
            await tx.execute(
                """INSERT INTO df.zens_ontology_cache(tenant_id,ontology_seq,doc)
                   VALUES($1,1,'{"format":1,"object_types":[{"key":"item","semantics":{"identity":
                   ["region"]},"properties":[{"key":"region"}]}]}')""",
                tenant,
            )
        wire.bind(service)
        return owner, member, outsider

    try:
        owner, member, outsider = client.run(seed())
        body = {
            "subject": {"type": "member", "ref": str(member.user_id)},
            "resource": {"type": "dataset", "ref": "raw.items"},
            "actions": ["query"],
            "row_filter": {
                "inherit_object": {"object": "item", "match": "identity", "columns": ["region"]}
            },
        }
        made = client.post("/api/v1/grants", json=body, **_auth(owner))
        assert made.status_code == 201, made.text
        self_body = {"dataset": "raw.items"}
        response = client.post("/api/v1/me/permissions/explain", json=self_body, **_auth(member))
        assert response.status_code == 200, response.text
        assert response.json()["columns"] == [{"name": "region", "rule": "visible"}]
        assert "synthetic-identity" not in response.text and "secret" not in response.text
        admin_body = {
            "subject": {"type": "member", "id": str(member.user_id)},
            "resource": {"type": "dataset", "name": "raw.items"},
        }
        admin = client.post("/api/v1/policy/explain", json=admin_body, **_auth(owner))
        assert admin.status_code == 200, admin.text
        assert "synthetic-identity" not in admin.text
        before = wire.calls
        assert (
            client.post("/api/v1/policy/explain", json=admin_body, **_auth(outsider)).status_code
            == 404
        )
        assert wire.calls == before
        wire.version = 5
        clock[0] += 61
        response = client.post("/api/v1/me/permissions/explain", json=self_body, **_auth(member))
        assert response.status_code == 503 and "synthetic-identity" not in response.text
        wire.version = 4

        async def revoke_scope() -> None:
            async with db.in_tenant(member.tenant_id) as tx:
                await tx.execute("UPDATE df.zens_installations SET scopes='{}'")

        client.run(revoke_scope())
        before = wire.calls
        assert (
            client.post(
                "/api/v1/me/permissions/explain", json=self_body, **_auth(member)
            ).status_code
            == 503
        )
        assert wire.calls == before
    finally:
        client.run(service.aclose())
        client.run(db.close())
        client.close()
