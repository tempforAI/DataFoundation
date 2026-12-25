"""Actual CSRF-protected logout ends only the browser's presented session."""

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


@pytest.mark.req("13:13-05")
def test_logout_revokes_only_presented_session(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        other = await new_tenant(db)
        member = await new_member(db, tenant)
        second = await new_member(db, tenant)
        outsider = await new_member(db, other)
        app = create_app(
            load_settings(base_env(DF_PUBLIC_URL="http://df.test"), Role.SERVER),
            db,
            StaticReadiness(),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://df.test"
        ) as client:
            cookies = f"df_session={member.token}; df_csrf=synthetic"
            assert (await client.get("/api/v1/me", headers={"cookie": cookies})).status_code == 200
            assert (
                await client.post("/sso/logout", headers={"cookie": cookies})
            ).status_code == 403
            assert (await client.get("/api/v1/me", headers={"cookie": cookies})).status_code == 200
            reply = await client.post(
                "/sso/logout", headers={"cookie": cookies, "x-csrf-token": "synthetic"}
            )
            assert reply.status_code == 204
            assert len(reply.headers.get_list("set-cookie")) == 2
            assert (await client.get("/api/v1/me", headers={"cookie": cookies})).status_code == 401
            for remaining in (second, outsider):
                assert (
                    await client.get(
                        "/api/v1/me", headers={"cookie": f"df_session={remaining.token}"}
                    )
                ).status_code == 200
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval("SELECT count(*) FROM df.web_sessions WHERE end_reason='logout'")
                == 1
            )

    run(with_db(migrated_db, body))
