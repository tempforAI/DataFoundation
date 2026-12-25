"""Actual PG settings permission/limits, engine runtime and sanitized connection facts."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.api.export_openapi import PAGE_ROUTERS
from datafoundation.api.settings_routes import router
from datafoundation.config import Role, Settings, load_settings
from datafoundation.gateway.assembly import create_query_assembly
from datafoundation.gateway.exports.jobs import _bounds
from datafoundation.gateway.service import QueryLimits, _normalized_limits
from datafoundation.store import Database
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_settings_actual_permissions_limits_usage_connection(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    for name in ("files", "incoming", "tmp/worker", "extensions"):
        (root / name).mkdir(parents=True, exist_ok=True)
    loaded = load_settings(
        base_env(
            db_url=migrated_db.app_dsn,
            admin_url=migrated_db.owner_dsn,
            DF_ENGINE_MEMORY_BUDGET="1GiB",
        ),
        Role.SERVER,
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})

    async def body(db: Database) -> None:
        tenant, other = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        member = await new_member(db, tenant)
        manager = await new_member(db, tenant, roles=("settings_admin",))
        foreign = await new_member(db, other, identity="owner")
        for t in (tenant, other):
            (root / "files" / str(t)).mkdir()
            async with db.in_tenant(t) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute(
                    "UPDATE df.org_snapshots SET synced_at=clock_timestamp(),member_count=3"
                )
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "INSERT INTO df.feature_grants(tenant_id,role_key,features) "
                "VALUES($1,'settings_admin',ARRAY['df.settings.manage'])",
                tenant,
            )
            await tx.execute(
                "UPDATE df.tenants SET file_bytes_used=1234,file_quota_bytes=98765, "
                "usage_updated_at=clock_timestamp(),lake_enabled=true, "
                "lake_bytes_used=444 WHERE id=$1",
                tenant,
            )
            await tx.execute(
                "UPDATE df.zens_installations SET scopes=ARRAY['openid','org.read'] "
                "WHERE tenant_id=$1",
                tenant,
            )
            await tx.execute(
                "UPDATE df.org_snapshots SET last_error_code='zens_unavailable', "
                "last_attempt_at=clock_timestamp()"
            )
            await tx.execute(
                "INSERT INTO df.tenant_egress_rules(tenant_id,kind,host,created_by) "
                "VALUES($1,'allow','private.example.test','synthetic')",
                tenant,
            )
            await tx.execute(
                "UPDATE df.tenant_settings SET query_limits=$2::jsonb WHERE tenant_id=$1",
                tenant,
                json.dumps({"agent": {"max_rows": 100}}),
            )
            initial = await tx.fetchval("SELECT policy_version FROM df.tenants WHERE id=$1", tenant)
        async with db.platform() as tx:
            await tx.execute("""UPDATE df.zens_link SET zens_url='https://user:NEVER-SHOW@main.example.test/private-path',
                scopes_requested=ARRAY['openid','org.read','ontology.read'],last_error_code='NEVER-SHOW',
                last_attempt_at=clock_timestamp() WHERE id=1""")
        assembly = create_query_assembly(
            settings, db, root / "extensions", container_limit_mib=2048
        )

        def headers(token: str) -> dict[str, str]:
            return {
                "cookie": f"__Host-df_session={token}; __Host-df_csrf=csrf",
                "x-csrf-token": "csrf",
            }

        try:
            app = create_app(
                settings,
                db,
                StaticReadiness(),
                routers=(*PAGE_ROUTERS, router),
                query_service=assembly.service,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as client:
                limits = "/api/v1/settings/limits"
                usage = "/api/v1/settings/usage"
                connection = "/api/v1/system/connection"
                assert (await client.get(limits)).status_code == 401
                for endpoint in (limits, usage, connection):
                    assert (
                        await client.get(endpoint, headers=headers(member.token))
                    ).status_code == 403
                initial_view = await client.get(limits, headers=headers(manager.token))
                assert initial_view.status_code == 200, initial_view.text
                v = initial_view.json()
                assert v["platform"]["web"]["max_rows"] == 20 and v["editable_channels"] == [
                    "web",
                    "sql",
                    "export",
                ]
                assert v["tenant"]["agent"]["max_rows"] == 100 and v["unsupported_existing"] is True
                for invalid in (
                    {"sql": {"max_rows": 10001}},
                    {"web": {"max_rows": 21}},
                    {"sql": {"max_rows": True}},
                    {"sql": {"max_rows": "2"}},
                    {"sql": {"concurrency_per_member": 1}},
                    {"agent": {"max_rows": 20}},
                    {"dashboard": {"max_rows": 2}},
                    {"export": {"max_bytes": 1}},
                    {"sql": {"timeout_seconds": 31}},
                ):
                    res = await client.put(
                        limits, headers=headers(manager.token), json={"tenant": invalid}
                    )
                    assert res.status_code == 422, res.text
                data = {
                    "tenant": {
                        "web": {"max_rows": 3},
                        "sql": {"max_rows": 2, "timeout_seconds": 10, "max_bytes": 4096},
                        "export": {"max_rows": 2, "timeout_seconds": 10, "max_bytes": 100000},
                    }
                }
                assert (
                    await client.put(
                        limits, headers={"cookie": headers(manager.token)["cookie"]}, json=data
                    )
                ).status_code == 403
                updated = await client.put(limits, headers=headers(manager.token), json=data)
                assert updated.status_code == 200, updated.text
                assert updated.json()["tenant"]["sql"]["max_rows"] == 2
                async with db.in_tenant(tenant) as tx:
                    raw = await tx.fetchval(
                        "SELECT query_limits::text FROM df.tenant_settings WHERE tenant_id=$1",
                        tenant,
                    )
                    assert _normalized_limits("sql", QueryLimits(), json.loads(raw)) == (
                        2,
                        10,
                        4096,
                    )
                    assert _normalized_limits("web", QueryLimits(), json.loads(raw))[0] == 3
                    assert _bounds(raw) == (2, 100000, 10)
                    assert (
                        await tx.fetchval(
                            "SELECT policy_version FROM df.tenants WHERE id=$1", tenant
                        )
                        == initial + 1
                    )
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.audit_log "
                            "WHERE action='settings.limits.update'"
                        )
                        == 1
                    )
                query = await client.post(
                    "/api/v1/queries",
                    headers=headers(owner.token),
                    json={
                        "sql": "SELECT 1 AS id UNION ALL SELECT 2 AS id UNION ALL SELECT 3 AS id",
                        "context": "console",
                    },
                )
                assert query.status_code == 200, query.text
                assert query.json()["row_count"] == 2 and query.json()["truncated"] is True
                over = await client.post(
                    "/api/v1/queries",
                    headers=headers(owner.token),
                    json={"sql": "SELECT 1", "context": "console", "limits": {"max_rows": 3}},
                )
                assert over.status_code != 200 and over.json()["error"]["code"] == "policy_error"
                assert (
                    await client.put(limits, headers=headers(manager.token), json=data)
                ).status_code == 200
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.audit_log "
                            "WHERE action='settings.limits.update'"
                        )
                        == 1
                    )
                    await tx.execute(
                        "UPDATE df.feature_grants SET features='{}' WHERE role_key='settings_admin'"
                    )
                assert (
                    await client.put(limits, headers=headers(manager.token), json=data)
                ).status_code == 403
                assert (await client.get(limits, headers=headers(foreign.token))).json()["tenant"][
                    "sql"
                ] is None
                amount = (await client.get(usage, headers=headers(owner.token))).json()
                assert (
                    amount["file_bytes_used"] == 1234
                    and amount["file_quota_bytes"] == 98765
                    and amount["usage_updated_at"] is not None
                )
                assert (
                    amount["lake_enabled"] is False
                    and amount["lake_bytes_used"] is None
                    and amount["lake_table_count"] is None
                )
                state = await client.get(connection, headers=headers(owner.token))
                assert state.status_code == 200, state.text
                assert (
                    state.json()["pairing"]["zens_host"] == "main.example.test"
                    and state.json()["pairing"]["last_error_code"] == "recorded_failure"
                )
                assert (
                    "NEVER-SHOW" not in state.text
                    and "private-path" not in state.text
                    and "private.example.test" not in state.text
                )
                assert state.json()["installation"]["scopes"] == [
                    "openid",
                    "org.read",
                ] and state.json()["installation"]["missing_scopes"] == ["ontology.read"]
                assert (
                    state.json()["org_snapshot"]["member_count"] == 3
                    and state.json()["egress_exception_exists"] is True
                    and state.json()["https"] is True
                )
                assert {x["category"] for x in state.json()["recent_failures"]} == {
                    "pairing",
                    "org_snapshot",
                }
                assert (await client.get(connection, headers=headers(foreign.token))).json()[
                    "egress_exception_exists"
                ] is False
        finally:
            assembly.close()

    run(with_db(migrated_db, body))
