"""One owner file-source key contract, not connectivity, upload or full G1-06."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect import source_routes
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.req("06:C-01")
def test_owner_file_source_keys_follow_c01(migrated_db: MetaDb, tmp_path: Path) -> None:
    # The original fixture creates and later drops one fresh migrated database;
    # the reviewed runner must provide a new, exclusive PostgreSQL container.
    root = tmp_path.resolve()
    assert root.is_dir() and not tuple(root.iterdir())
    loaded = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})
    cases = (
        ("erp", 201),
        ("erp_2", 201),
        ("Erp", 422),
        ("1erp", 422),
        ("raw", 422),
        ("src_x", 422),
        ("_dfx", 422),
        ("a" * 33, 422),
        ("erp", 409),
    )
    names = tuple(f"C01 sample {index:02d}" for index in range(1, 10))
    keys = tuple(dict.fromkeys(key for key, _ in cases))
    assert tuple(len(key) for key, _ in cases) == (3, 5, 3, 4, 3, 5, 4, 33, 3)
    assert cases[7][0].isascii() and len(keys) == 8
    assert len(names) == len(set(names)) == len(cases) == 9

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp() "
                "WHERE id=$1",
                tenant,
            )
            await tx.execute(
                "UPDATE df.org_snapshots SET synced_at=clock_timestamp() WHERE tenant_id=$1",
                tenant,
            )
        principal = await resolve_session(db, owner.token)
        assert principal.tenant_id == tenant and principal.user_id == owner.user_id
        assert principal.identity == "owner" and principal.has("df.source.manage")
        accepted: list[UUID] = []
        statuses: list[int] = []

        async def assert_registry() -> None:
            # This statement returns only four scalar counts. Metadata checks
            # compare the two IDs already returned to this owner, not row
            # contents from other sources or from any other tenant.
            async with db.in_tenant(tenant) as tx:
                row = await tx.fetchrow(
                    """SELECT
                           count(*) FILTER (
                             WHERE key=ANY($2::text[]) OR name=ANY($3::text[])
                           ) AS candidate_count,
                           count(*) FILTER (
                             WHERE owner_id=$4 OR created_by=$4
                           ) AS actor_count,
                           count(*) FILTER (
                             WHERE id=$5::uuid AND key='erp' AND name=$7
                               AND type='file' AND lifecycle='draft'
                               AND owner_id=$4 AND created_by=$4
                           ) AS first_exact,
                           count(*) FILTER (
                             WHERE id=$6::uuid AND key='erp_2' AND name=$8
                               AND type='file' AND lifecycle='draft'
                               AND owner_id=$4 AND created_by=$4
                           ) AS second_exact
                       FROM df.sources
                       WHERE tenant_id=$1
                         AND (key=ANY($2::text[]) OR name=ANY($3::text[])
                              OR owner_id=$4 OR created_by=$4)""",
                    tenant,
                    list(keys),
                    list(names),
                    owner.user_id,
                    accepted[0] if accepted else None,
                    accepted[1] if len(accepted) == 2 else None,
                    names[0],
                    names[1],
                )
            assert row is not None
            assert row["candidate_count"] == row["actor_count"] == len(accepted)
            assert row["first_exact"] == int(bool(accepted))
            assert row["second_exact"] == int(len(accepted) == 2)

        app = create_app(settings, db, StaticReadiness(), routers=[source_routes.router])
        headers = {
            "cookie": f"__Host-df_session={owner.token}; __Host-df_csrf=fixture",
            "x-csrf-token": "fixture",
        }
        await assert_registry()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:
            for (key, expected_status), name in zip(cases, names, strict=True):
                response = await client.post(
                    "/api/v1/sources",
                    headers=headers,
                    json={"key": key, "name": name, "type": "file", "config": {}},
                )
                statuses.append(response.status_code)
                assert response.status_code == expected_status
                reply = response.json()
                if expected_status == 201:
                    source = UUID(reply["id"])
                    assert source.version == 4 and source not in accepted
                    assert reply["key"] == key and reply["name"] == name
                    assert reply["type"] == "file" and reply["lifecycle"] == "draft"
                    assert reply["owner"]["id"] == str(owner.user_id)
                    accepted.append(source)
                else:
                    assert set(reply) == {"error"} and isinstance(reply["error"], dict)
                    if expected_status == 409:
                        assert reply["error"]["code"] == "source_key_taken"
                await assert_registry()

        assert statuses == [201, 201, 422, 422, 422, 422, 422, 422, 409]
        assert len(accepted) == 2
        assert not tuple(root.iterdir())

    run(with_db(migrated_db, body))
