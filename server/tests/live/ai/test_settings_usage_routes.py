"""Real PG settings/usage and gateway admission, no external model or customer data."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import httpx
import pytest

from datafoundation.ai.errors import AiError
from datafoundation.ai.gateway import Caller, Gateway
from datafoundation.ai.settings_routes import router
from datafoundation.api.app import create_app
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.live.ai.test_gateway_reservation import SCHEMA, BlockingProvider, prompt
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_real_ai_settings_usage_reservation_and_revocation(migrated_db: MetaDb) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )

    async def body(db: Database) -> None:
        a, b = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, a, identity="owner")
        other = await new_member(db, b, identity="owner")
        member = await new_member(db, a)
        manager = await new_member(db, a, roles=("settings_admin",))
        for tenant in (a, b):
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
        async with db.in_tenant(a) as tx:
            await tx.execute(
                "INSERT INTO df.feature_grants(tenant_id,role_key,features) "
                "VALUES($1,'settings_admin',ARRAY['df.settings.manage'])",
                a,
            )

        def headers(token: str, csrf: bool = True) -> dict[str, str]:
            result = {"cookie": f"__Host-df_session={token}; __Host-df_csrf=csrf"}
            return result | ({"x-csrf-token": "csrf"} if csrf else {})

        app = create_app(settings, db, StaticReadiness(), routers=[router])
        path = "/api/v1/ai/settings"
        usage = "/api/v1/ai/usage"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, headers=headers(member.token))).status_code == 403
            assert (
                await client.put(
                    path, headers=headers(owner.token, False), json={"monthly_token_limit": 2}
                )
            ).status_code == 403
            viewed = await client.get(path, headers=headers(manager.token))
            assert viewed.status_code == 200, viewed.text
            assert viewed.json()["model"] == "fake-rules-v1" and len(viewed.json()["features"]) == 8
            for invalid in (
                {"monthly_token_limit": -1},
                {"samples_to_model": None},
                {"features": {"catalog": "true"}},
                {"provider": "some"},
            ):
                bad = await client.put(path, headers=headers(owner.token), json=invalid)
                assert (
                    bad.status_code == 422 and bad.json()["error"]["code"] == "ai_settings_invalid"
                ), bad.text
            for days in ("0", "366", "abc", "-1"):
                assert (
                    await client.get(usage, headers=headers(owner.token), params={"days": days})
                ).status_code == 400
            ready = BlockingProvider()
            ready.release.set()
            gateway = Gateway(db, ready, retries=0)
            await gateway.complete(Caller(a, owner.user_id, uuid4()), prompt(), SCHEMA)
            await gateway.complete(Caller(b, other.user_id, uuid4()), prompt(), SCHEMA)
            waiting = BlockingProvider()
            running = asyncio.create_task(
                Gateway(db, waiting, retries=0).complete(
                    Caller(a, owner.user_id, uuid4()), prompt(), SCHEMA
                )
            )
            try:
                await asyncio.wait_for(waiting.started.wait(), 2)
                summary = await client.get(
                    usage, headers=headers(manager.token), params={"days": "30"}
                )
                assert summary.status_code == 200, summary.text
                data = summary.json()
                assert data["month"]["used"] == 20 and data["month"]["reserved"] > 0
                assert data["by_feature"][0]["used"] == 20 and data["by_user"][0]["user_id"] == str(
                    owner.user_id
                )
                assert data["by_user_total"] == 1 and not data["by_user_truncated"]
                assert data["timezone"] == "Asia/Shanghai"
                foreign = await client.get(
                    usage, headers=headers(other.token), params={"days": "30"}
                )
                assert (
                    foreign.json()["month"]["used"] == 20
                    and foreign.json()["month"]["reserved"] == 0
                )
                # Exact current use: no model admission after actual API edit.
                patched = await asyncio.wait_for(
                    client.put(
                        path,
                        headers=headers(manager.token),
                        json={"monthly_token_limit": 20, "features": {"catalog": False}},
                    ),
                    2,
                )
                assert patched.status_code == 200, patched.text
                assert (
                    patched.json()["features"]["catalog"] is False
                    and patched.json()["features"]["connect"] is True
                )
                with pytest.raises(AiError, match="ai_quota_exceeded"):
                    await gateway.complete(Caller(a, owner.user_id, uuid4()), prompt(), SCHEMA)
                waiting.release.set()
                with pytest.raises(AiError, match="permission_denied"):
                    await running
            finally:
                waiting.release.set()
                if not running.done():
                    try:
                        await running
                    except AiError:
                        pass
            final = await client.get(usage, headers=headers(owner.token), params={"days": "1"})
            assert final.status_code == 200, final.text
            assert final.json()["month"] == {"used": 40, "limit": 20, "reserved": 0}
            assert final.json()["by_day"][0]["used"] == 40
            assert ready.calls == 2 and waiting.calls == 1
            # Actual business-time day boundary: insert one historical usage
            # just before today's local midnight, not a fabricated summary.
            async with db.in_tenant(a) as tx:
                await tx.execute(
                    """INSERT INTO df.ai_usage
                    (tenant_id,feature,task,channel,provider,model,input_tokens,
                     output_tokens,outcome,created_at)
                    VALUES($1,'ai.catalog','catalog.describe_table','job','fake','fixture',1,2,'ok',
                    (date_trunc('day',clock_timestamp() AT TIME ZONE 'Asia/Shanghai')
                     - interval '1 second') AT TIME ZONE 'Asia/Shanghai')""",
                    a,
                )
            today = await client.get(usage, headers=headers(owner.token), params={"days": "1"})
            assert sum(x["used"] for x in today.json()["by_day"]) == 40
            broader = await client.get(usage, headers=headers(owner.token), params={"days": "2"})
            assert sum(x["used"] for x in broader.json()["by_day"]) == 43
            async with db.in_tenant(a) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.audit_log WHERE action='ai.settings_update'"
                    )
                    == 1
                )
                await tx.execute("DELETE FROM df.feature_grants WHERE role_key='settings_admin'")
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            assert (await client.get(path, headers=headers(manager.token))).status_code == 403

    run(with_db(migrated_db, body))
