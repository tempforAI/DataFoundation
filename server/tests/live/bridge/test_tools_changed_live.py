"""Post-commit catalogue change signal with a real signed peer and isolated PG."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.paired_sso import PairedSso, load_paired_sso
from datafoundation.bridge.pairing import pair_once
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.runtime import BridgeRuntime
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.startup import check_master_key
from datafoundation.store import Database
from datafoundation.tenancy.provision import resume_tenant, suspend_tenant
from tests.bridge.test_pairing_org import pair_result
from tests.bridge.test_sso_flow import Setup, b64
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("11:11-04")
def test_tools_changed_post_commit_real_installation_lifecycle(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        setup = Setup()
        setup.now = datetime.now(UTC)
        kid = "zk_20261224_12345678"
        paired: PairedSso | None = None

        def sign(claims: dict[str, object]) -> str:
            head = b64(json.dumps({"alg": "EdDSA", "typ": "zens-sa+jwt", "kid": kid}).encode())
            payload = b64(json.dumps(claims).encode())
            prefix = head + "." + payload
            return prefix + "." + b64(setup.key.sign(prefix.encode()))

        tenant = UUID(setup.tenant)
        scopes = ["agent.tools"]
        install_status = "active"
        reply_code = 204
        notices: list[tuple[str, ...]] = []

        async def peer(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "zens.test"
            if request.url.path == Endpoint.PAIR.value:
                response = pair_result()
                response["client_id"] = setup.client_id
                response["client_secret"] = "zcs_" + secrets.token_urlsafe(32)
                response["installations"][0] = {
                    "tenant_id": setup.tenant,
                    "tenant_name": "Synthetic",
                    "installation_id": setup.install,
                    "key": "df",
                    "status": "active",
                    "scopes": scopes,
                    "service_account_id": setup.account,
                }
                return httpx.Response(201, json=response)
            if request.url.path == Endpoint.JWKS.value:
                return httpx.Response(
                    200,
                    json={
                        "keys": [
                            {
                                "alg": "EdDSA",
                                "kid": kid,
                                "kty": "OKP",
                                "crv": "Ed25519",
                                "use": "sig",
                                "x": b64(setup.key.public_key().public_bytes_raw()),
                            }
                        ]
                    },
                )
            if request.url.path == Endpoint.INSTALLATIONS.value:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "tenant_id": setup.tenant,
                                "tenant_name": "Synthetic",
                                "installation_id": setup.install,
                                "key": "df",
                                "status": install_status,
                                "scopes": scopes,
                                "service_account_id": setup.account,
                            }
                        ],
                        "total": 1,
                    },
                )
            if request.url.path == Endpoint.OAUTH_EXCHANGE.value:
                assert json.loads(request.content)["tenant_id"] == setup.tenant
                token = sign(
                    setup.base(600)
                    | {
                        "ext": "df",
                        "sub": setup.account,
                        "aud": ["zens-api"],
                        "cid": setup.client_id,
                        "scope": " ".join(scopes),
                    },
                )
                return httpx.Response(
                    200,
                    json={
                        "access_token": token,
                        "token_type": "Bearer",
                        "expires_in": 600,
                        "installation_id": setup.install,
                        "service_account_id": setup.account,
                    },
                )
            assert request.url.path == Endpoint.TOOLS_CHANGED.value
            assert paired is not None
            actual = await paired.protocol.verifier.service_account(
                request.headers["Authorization"].removeprefix("Bearer "),
                tenant_id=setup.tenant,
                installation_id=setup.install,
                account_id=setup.account,
            )
            assert "agent.tools" in actual["scope"].split()
            assert json.loads(request.content) == {}
            # A separate actual transaction at time of send must see the
            # committed installation and active tenant, proving post-commit.
            async with db.in_tenant(tenant) as tx:
                row = await tx.fetchrow(
                    """SELECT i.scopes,i.installation_id,i.service_account_id,i.status,
                         t.status AS tenant_status
                       FROM df.zens_installations i JOIN df.tenants t ON i.tenant_id=t.id
                       WHERE i.tenant_id=$1""",
                    tenant,
                )
                assert row is not None
                assert row["status"] == row["tenant_status"] == "active"
                assert str(row["installation_id"]) == setup.install
                assert str(row["service_account_id"]) == setup.account
                assert set(row["scopes"]) == set(scopes)
            notices.append(tuple(scopes))
            return httpx.Response(reply_code)

        def make(_: Settings) -> ZensClient:
            return ZensClient("https://zens.test", transport=httpx.MockTransport(peer))

        settings = load_settings(
            base_env(
                DF_PUBLIC_URL="https://df.test",
                DF_ZENS_URL="https://zens.test",
                DF_PAIRING_CODE="zp1_" + "a" * 32,
            ),
            Role.SERVER,
        )
        bootstrap = make(settings)
        try:
            await check_master_key(db, settings)
            assert await pair_once(db, settings, bootstrap)
        finally:
            await bootstrap.aclose()
        paired = await load_paired_sso(db, settings, transport=httpx.MockTransport(peer))
        assert paired is not None
        runtime = BridgeRuntime(db, settings, FastAPI(), paired, make=make)
        runtime.include_verified_protocol(paired)
        try:
            await runtime.refresh()
            assert notices == [("agent.tools",)]
            await runtime.refresh()
            assert len(notices) == 1
            scopes.append("agent.actions")
            await runtime.refresh()
            assert notices[-1] == ("agent.tools", "agent.actions") and len(notices) == 2

            # Disable/revoke must not contact the notification endpoint.
            install_status = "disabled"
            await runtime.refresh()
            assert len(notices) == 2
            install_status = "active"
            await runtime.refresh()
            assert len(notices) == 3
            await suspend_tenant(db, tenant, "operator", SYSTEM_CLOCK)
            await runtime.refresh()
            assert len(notices) == 3
            assert await resume_tenant(db, tenant, operator_only=True)
            await runtime.refresh()
            assert len(notices) == 4

            previous = runtime._catalog_announced[tenant]
            scopes.remove("agent.actions")
            reply_code = 500
            await runtime.refresh()
            assert len(notices) == 5 and runtime._catalog_announced[tenant] == previous
            # The failed post-commit notice never rolls back local activation/scopes.
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval(
                    "SELECT scopes FROM df.zens_installations WHERE tenant_id=$1", tenant
                ) == ["agent.tools"]
            await runtime.refresh()
            assert len(notices) == 5
            retry = runtime._catalog_retry[tenant]
            runtime._catalog_retry[tenant] = (*retry[:3], 0)
            reply_code = 204
            await runtime.refresh()
            assert len(notices) == 6 and runtime._catalog_announced[tenant] != previous
            # Current global scope denial takes precedence over an older in-memory
            # allowed tuple even if the authoritative installation view changes.
            async with db.platform() as tx:
                await tx.execute(
                    "UPDATE df.zens_link SET scopes_allowed="
                    "array_remove(scopes_allowed,'agent.tools')"
                )
            scopes.append("agent.actions")
            await runtime.refresh()
            assert len(notices) == 6
            async with db.platform() as tx:
                await tx.execute(
                    "UPDATE df.zens_link SET scopes_allowed="
                    "array_append(scopes_allowed,'agent.tools')"
                )
            await runtime.refresh()
            assert len(notices) == 7
        finally:
            await runtime.aclose()
            await setup.client.aclose()

    run(with_db(migrated_db, body))
