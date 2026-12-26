"""Paired application composition against real migrated PostgreSQL and ASGI."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from datafoundation.api.app import create_app
from datafoundation.bridge.org_snapshot import parse_pages, publish_snapshot
from datafoundation.bridge.paired_sso import PairedSsoError, load_paired_sso
from datafoundation.bridge.paths import AUTHORIZE_PAGE, Endpoint
from datafoundation.config import Role, load_settings
from datafoundation.startup import check_master_key
from datafoundation.store import Database
from datafoundation.store.sealing import platform_aad, seal
from datafoundation.tenancy.principal import Unauthenticated, resolve_session
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


class Readiness:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def checks(self) -> dict[str, str]:
        return dict.fromkeys(
            ("database", "migrations", "master_key", "data_dirs", "extensions"), "ok"
        )

    async def paired(self) -> bool:
        async with self.db.platform() as tx:
            return bool(await tx.fetchval("SELECT EXISTS (SELECT 1 FROM df.list_tenants())"))

    async def warnings(self) -> list[str]:
        return []


def test_paired_sso_composition_session_refresh_and_key_change(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        settings = load_settings(
            base_env(DF_PUBLIC_URL="https://df.test", DF_ZENS_URL="https://zens.test"), Role.SERVER
        )
        client_id, tenant, install, account, user = (uuid4() for _ in range(5))
        credential = "zcs_" + secrets.token_urlsafe(32)
        signer = Ed25519PrivateKey.generate()
        public = b64(signer.public_key().public_bytes_raw())
        nonce = ""
        challenge = ""
        requests: list[str] = []

        def sign(typ: str, claims: dict[str, Any]) -> str:
            now = int(datetime.now(UTC).timestamp())
            body = {
                "iss": "zens",
                "sub": str(user),
                "tid": str(tenant),
                "iid": str(install),
                "ext": "df",
                "jti": str(uuid4()),
                "iat": now,
                "exp": now + 300,
            } | claims
            prefix = b64(
                json.dumps({"alg": "EdDSA", "typ": typ, "kid": "zk_20270101_12345678"}).encode()
            )
            prefix += "." + b64(json.dumps(body).encode())
            return prefix + "." + b64(signer.sign(prefix.encode()))

        def upstream(request: httpx.Request) -> httpx.Response:
            requests.append(request.url.path)
            if request.url.path == Endpoint.JWKS.value:
                return httpx.Response(
                    200,
                    json={
                        "keys": [
                            {
                                "kty": "OKP",
                                "crv": "Ed25519",
                                "alg": "EdDSA",
                                "use": "sig",
                                "kid": "zk_20270101_12345678",
                                "x": public,
                            }
                        ]
                    },
                )
            assert request.url.path == Endpoint.OAUTH_EXCHANGE.value
            assert (
                request.headers["authorization"]
                == "Basic " + base64.b64encode(f"{client_id}:{credential}".encode()).decode()
            )
            payload = json.loads(request.content)
            assert b64(hashlib.sha256(payload["code_verifier"].encode()).digest()) == challenge
            assert payload["redirect_uri"] == "https://df.test/sso/callback"
            return httpx.Response(
                200,
                json={
                    "id_token": sign(
                        "JWT",
                        {
                            "aud": str(client_id),
                            "nonce": nonce,
                            "name": "Member",
                            "tenant_name": "Tenant",
                            "auth_time": 1,
                        },
                    ),
                    "access_token": sign(
                        "zens-user+jwt",
                        {
                            "aud": ["zens-api", str(client_id)],
                            "cid": str(client_id),
                            "scope": "openid",
                            "pur": "sso",
                        },
                    ),
                    "token_type": "Bearer",
                    "expires_in": 300,
                },
            )

        await check_master_key(db, settings)
        transport = httpx.MockTransport(upstream)
        assert await load_paired_sso(db, settings, transport=transport) is None
        baseline = create_app(settings, db, Readiness(db))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=baseline), base_url="https://df.test"
        ) as browser:
            old_health = await browser.get("/healthz")
            ext_health = await browser.get("/zens/v1/health")
            assert ext_health.status_code == 200
            assert ext_health.headers["content-type"] == "application/json; charset=utf-8"
            assert ext_health.headers["x-request-id"]
            old_ready = await browser.get("/readyz")
            old_me = await browser.get("/api/v1/me")
            assert (old_health.status_code, old_ready.status_code, old_me.status_code) == (
                200,
                200,
                401,
            )
            assert (await browser.get("/sso/login")).status_code == 404
        assert not requests

        async with db.in_tenant(tenant) as tx:
            await tx.execute("INSERT INTO df.tenants(id,name) VALUES($1,'Tenant')", tenant)
            await tx.execute(
                """INSERT INTO df.zens_installations
                   (tenant_id,installation_id,service_account_id,status)
                   VALUES($1,$2,$3,'active')""",
                tenant,
                install,
                account,
            )
            await tx.execute(
                """INSERT INTO df.org_members(tenant_id,id,name,status,identity)
                   VALUES($1,$2,'Member','active','member')""",
                tenant,
                user,
            )
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.org_snapshots(tenant_id,authz_version,timezone,generated_at)
                   VALUES($1,1,'UTC',clock_timestamp())""",
                tenant,
            )
            await tx.execute(
                "UPDATE df.tenants SET org_synced_at=clock_timestamp() WHERE id=$1", tenant
            )
        endpoints = {
            "token": Endpoint.OAUTH_EXCHANGE.value,
            "jwks": Endpoint.JWKS.value,
            "userinfo": Endpoint.USERINFO.value,
            "authorize_page": AUTHORIZE_PAGE,
        }
        manifest = {
            "key": "df",
            "web_origin": "https://df.test",
            "base_url": "https://df.test",
            "sso": {
                "redirect_uris": ["https://df.test/sso/callback"],
                "initiate_login_uri": "https://df.test/sso/initiate",
            },
        }
        material = seal(
            settings.master_key, credential.encode(), platform_aad("zens_client_secret", 1)
        )
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.zens_link
                   (state,zens_url,client_id,issuer,protocol_version,endpoints,timezone,
                    scopes_allowed,manifest,base_url,web_origin,paired_at)
                   VALUES('paired','https://zens.test',$1,'zens','1.0',$2,'UTC',
                          ARRAY['openid'],$3,'https://df.test','https://df.test',clock_timestamp())""",
                client_id,
                json.dumps(endpoints),
                json.dumps(manifest),
            )
            await tx.execute(
                """INSERT INTO df.platform_secrets
                   (name,version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext)
                   VALUES('zens_client_secret',1,$1,$2,$3,$4,$5)""",
                material.kek_id,
                material.wrapped_dek,
                material.dek_nonce,
                material.nonce,
                material.ciphertext,
            )
        paired = await load_paired_sso(db, settings, transport=transport)
        assert paired is not None
        assert not requests
        try:
            app = create_app(settings, db, Readiness(db), sso=paired.flow)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as browser:
                assert (await browser.get("/healthz")).json() == old_health.json()
                new_ready = (await browser.get("/readyz")).json()
                assert new_ready == (old_ready.json() | {"paired": True})
                assert (await browser.get("/api/v1/me")).json() == old_me.json()
                start = await browser.get("/sso/login", params={"target": "/app/"})
                assert start.status_code == 302
                args = parse_qs(urlsplit(start.headers["location"]).query)
                nonce, challenge = args["nonce"][0], args["code_challenge"][0]
                signed_in = await browser.get(
                    "/sso/callback",
                    params={"state": args["state"][0], "iss": "zens", "code": "synthetic"},
                )
                assert signed_in.status_code == 302
                assert signed_in.headers["location"] == "/app/"
                token = browser.cookies["__Host-df_session"]
                who = await browser.get("/api/v1/me")
                assert who.status_code == 200
                assert who.json()["user"]["id"] == str(user)
                assert (await resolve_session(db, token)).user_id == user
                async with db.platform() as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.zens_jwks_keys WHERE absent_since IS NULL"
                        )
                        == 1
                    )
                count = len(requests)
                warmed = await load_paired_sso(db, settings, transport=transport)
                assert warmed is not None
                await warmed.aclose()
                assert len(requests) == count
                async with db.in_tenant(tenant) as tx:
                    before = await tx.fetchrow(
                        "SELECT last_seen_at,member_checked_at,idle_expires_at "
                        "FROM df.web_sessions WHERE user_id=$1",
                        user,
                    )
                    await tx.execute(
                        "UPDATE df.org_snapshots SET synced_at=clock_timestamp()"
                        "-interval '16 minutes' "
                        "WHERE tenant_id=$1",
                        tenant,
                    )
                    await tx.execute(
                        "UPDATE df.tenants SET org_synced_at=clock_timestamp()"
                        "-interval '16 minutes' "
                        "WHERE id=$1",
                        tenant,
                    )
                assert (await browser.get("/api/v1/me")).status_code == 401
                async with db.in_tenant(tenant) as tx:
                    after = await tx.fetchrow(
                        "SELECT last_seen_at,member_checked_at,idle_expires_at "
                        "FROM df.web_sessions WHERE user_id=$1",
                        user,
                    )
                    assert after == before
                fresh = {
                    "authz_version": 2,
                    "timezone": "UTC",
                    "generated_at": datetime.now(UTC).isoformat(),
                    "departments": [],
                    "roles": [
                        {
                            "key": "member",
                            "name": "Member",
                            "builtin": "member",
                            "description": "",
                            "features": [],
                        }
                    ],
                    "members": {
                        "items": [
                            {
                                "id": str(user),
                                "name": "Member",
                                "email": "",
                                "status": "active",
                                "identity": "member",
                                "department_id": None,
                                "roles": ["member"],
                            }
                        ],
                        "total": 1,
                        "limit": 1000,
                        "offset": 0,
                    },
                }
                assert await publish_snapshot(db, tenant, install, parse_pages([fresh]))
                assert (await browser.get("/api/v1/me")).status_code == 200
                async with db.in_tenant(tenant) as tx:
                    assert await tx.fetchval(
                        """SELECT s.member_checked_at=LEAST(t.org_synced_at,o.synced_at,i.synced_at)
                           FROM df.web_sessions s JOIN df.tenants t ON t.id=s.tenant_id
                           JOIN df.org_snapshots o ON o.tenant_id=t.id
                           JOIN df.zens_installations i ON i.tenant_id=t.id WHERE s.user_id=$1""",
                        user,
                    )

                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        """UPDATE df.web_sessions
                              SET idle_expires_at=clock_timestamp()+interval '5 seconds'
                           WHERE user_id=$1""",
                        user,
                    )
                await resolve_session(db, token)
                async with db.in_tenant(tenant) as tx:
                    renewed = await tx.fetchval(
                        """SELECT idle_expires_at > clock_timestamp()+interval '29 minutes'
                           FROM df.web_sessions WHERE user_id=$1""",
                        user,
                    )
                    assert renewed is True
                    await tx.execute(
                        "UPDATE df.org_members SET status='disabled' WHERE id=$1", user
                    )
                with pytest.raises(Unauthenticated):
                    await resolve_session(db, token)
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT end_reason FROM df.web_sessions WHERE user_id=$1", user
                        )
                        == "member_unavailable"
                    )
                async with db.platform() as tx:
                    await tx.execute(
                        "UPDATE df.platform_secrets SET version=2 WHERE name='zens_client_secret'"
                    )
                count = len(requests)
                assert (await browser.get("/sso/login")).status_code == 400
                assert len(requests) == count
                with pytest.raises(PairedSsoError):
                    await load_paired_sso(db, settings, transport=transport)
        finally:
            await paired.aclose()

    run(with_db(migrated_db, body))
