from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import secrets
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI

from datafoundation.actions.backend import ProductionBackend
from datafoundation.actions.runs import Actions, Caller
from datafoundation.api.errors import install_error_handlers
from datafoundation.bridge.paired_sso import load_paired_sso
from datafoundation.bridge.paths import AUTHORIZE_PAGE, Endpoint
from datafoundation.bridge.protocol import create_protocol_router
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import file_http_source
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.file_http_source import FileHttpSources, SourceDefinition
from datafoundation.connect.http import transport
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext
from datafoundation.jobs.runtime import build_registry
from datafoundation.startup import check_master_key
from datafoundation.store import Database
from datafoundation.store.sealing import platform_aad, seal
from datafoundation.tenancy.principal import resolve_session
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("11:11-22")
def test_actual_paired_composition_signed_callback_and_default_worker(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = load_settings(
        base_env(
            db_url=migrated_db.app_dsn,
            admin_url=migrated_db.owner_dsn,
            DF_PUBLIC_URL="https://df.test",
            DF_ZENS_URL="https://zens.test",
        ),
        Role.SERVER,
    )
    calls: list[bytes] = []

    async def body(db: Database) -> None:
        await check_master_key(db, settings)
        # Default loader genuinely fails closed before pairing.
        assert await load_paired_sso(db, settings) is None
        client_id = uuid4()
        private = Ed25519PrivateKey.generate()
        kid = "zk_20261224_12345678"
        encrypted = seal(
            settings.master_key,
            ("zcs_" + secrets.token_urlsafe(32)).encode(),
            platform_aad("zens_client_secret", 1),
        )
        endpoints = {
            "token": Endpoint.OAUTH_EXCHANGE.value,
            "jwks": Endpoint.JWKS.value,
            "userinfo": Endpoint.USERINFO.value,
            "authorize_page": AUTHORIZE_PAGE,
        }
        manifest = {
            "key": "df",
            "base_url": "https://df.test",
            "web_origin": "https://df.test",
            "sso": {
                "redirect_uris": ["https://df.test/sso/callback"],
                "initiate_login_uri": "https://df.test/sso/initiate",
            },
        }
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.zens_link(id,state,zens_url,client_id,issuer,protocol_version,
                    endpoints,timezone,scopes_allowed,manifest,base_url,web_origin,paired_at)
                    VALUES(1,'paired','https://zens.test',$1,'zens','1.0',$2::jsonb,'UTC',
                    ARRAY['openid'],$3::jsonb,'https://df.test','https://df.test',clock_timestamp())""",
                client_id,
                json.dumps(endpoints),
                json.dumps(manifest),
            )
            await tx.execute(
                """INSERT INTO df.platform_secrets(name,version,kek_id,wrapped_dek,
                    dek_nonce,nonce,ciphertext)
                    VALUES('zens_client_secret',1,$1,$2,$3,$4,$5)""",
                encrypted.kek_id,
                encrypted.wrapped_dek,
                encrypted.dek_nonce,
                encrypted.nonce,
                encrypted.ciphertext,
            )
            await tx.execute(
                """INSERT INTO df.zens_jwks_keys(kid,kty,crv,alg,x)
                    VALUES($1,'OKP','Ed25519','EdDSA',$2)""",
                kid,
                b64(private.public_key().public_bytes_raw()),
            )

        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        principal = await resolve_session(db, owner.token)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            installation = await tx.fetchval("SELECT installation_id FROM df.zens_installations")
        assert isinstance(installation, UUID)

        def no_upstream(_: httpx.Request) -> httpx.Response:
            raise AssertionError("persisted JWKS should suffice")

        paired = await load_paired_sso(db, settings, transport=httpx.MockTransport(no_upstream))
        assert paired and paired.protocol.action_callbacks is not None

        async def target(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                hdr = await reader.readuntil(b"\r\n\r\n")
                calls.append(hdr)
                for line in hdr.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        n = int(line.split(b":", 1)[1])
                        if n:
                            await reader.readexactly(n)
                response = b'[{"id":1}]' if b"/read " in hdr else b'{"ok":true}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(response)}\r\nConnection: close\r\n\r\n".encode()
                    + response
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(target, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            async with server:

                async def pin(policy: EgressPolicy, host: str, requested: int) -> PinnedTarget:
                    assert host == "fixture.test" and requested == port
                    return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), requested)

                monkeypatch.setattr(file_http_source, "pin_target", pin)
                monkeypatch.setattr(transport, "pin_target", pin)
                spec = {
                    "spec_version": 1,
                    "base_url": f"http://fixture.test:{port}",
                    "auth": {"type": "bearer", "secret": "token"},
                    "test_endpoint": "read",
                    "read_endpoints": [
                        {"key": "read", "name": "Read", "method": "GET", "path": "/read"}
                    ],
                    "write_endpoints": [
                        {
                            "key": "send",
                            "name": "Send",
                            "method": "POST",
                            "path": "/send",
                            "body": {"x": "{{params.x}}"},
                            "idempotency_header": "Idempotency-Key",
                        }
                    ],
                }
                sources = FileHttpSources(db, settings)
                source = await sources.create(
                    principal,
                    SourceDefinition("fixture", "Fixture", "http_api", spec, allow_actions=True),
                    {"token": Secret("fixture-token")},
                )
                await sources.test_http(principal, source.id)
                await sources.enable(principal, source.id)
                action = uuid4()
                schema = {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["x"],
                    "properties": {"x": {"type": "string", "maxLength": 20}},
                }
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        """INSERT INTO df.actions(id,tenant_id,key,name,description,source_id,
                        target,
                        params_schema,confirm_template,enabled,agent_enabled,owner_id)
                        VALUES($1,$2,'send','Send','Synthetic paired action',$3,$4::jsonb,$5::jsonb,
                        'Send {{params.x}}',true,true,$6)""",
                        action,
                        tenant,
                        source.id,
                        json.dumps({"kind": "http", "write_endpoint": "send"}),
                        json.dumps(schema),
                        owner.user_id,
                    )
                service = Actions(db, settings.master_key, ProductionBackend(db, settings))
                proposal = await service.propose(
                    Caller(tenant, owner.user_id, "agent", uuid4(), turn=uuid4()),
                    action,
                    {"x": "test"},
                )
                assert len(calls) == 1
                app = FastAPI()
                install_error_handlers(app)
                app.include_router(create_protocol_router(paired.protocol))

                def signed() -> str:
                    now = int(datetime.now(UTC).timestamp())
                    claims = {
                        "iss": "zens",
                        "ext": "df",
                        "sub": str(owner.user_id),
                        "tid": str(tenant),
                        "iid": str(installation),
                        "jti": str(uuid4()),
                        "iat": now,
                        "exp": now + 60,
                        "aud": ["zens-api", str(client_id)],
                        "cid": str(client_id),
                        "scope": "records.read",
                        "pur": "action",
                        "act": "execute",
                        "prv": str(proposal.id),
                    }
                    prefix = (
                        b64(
                            json.dumps(
                                {"alg": "EdDSA", "typ": "zens-user+jwt", "kid": kid}
                            ).encode()
                        )
                        + "."
                    )
                    prefix += b64(json.dumps(claims).encode())
                    return prefix + "." + b64(private.sign(prefix.encode()))

                payload = {
                    "proposal_id": "fixture",
                    "tool": "action_propose",
                    "confirmed_by": {"id": str(owner.user_id), "name": "Owner"},
                    "confirmed_at": datetime.now(UTC).isoformat(),
                }
                registry = build_registry(settings, db=db)
                assert "action_execute" in registry.claimable(embedded=True)

                async def worker() -> None:
                    for _ in range(100):
                        job = await claim(db, ("action_execute",), 2, "paired-fixture-worker")
                        if job is None:
                            await asyncio.sleep(0.02)
                            continue
                        entry = registry.get("action_execute")
                        assert entry
                        result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
                        async with db.in_tenant(tenant) as tx:
                            await finish(tx, job, "done", result=result)
                        return
                    raise AssertionError("no queued action")

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="https://df.test"
                ) as browser:
                    headers = {
                        "Authorization": "Bearer " + signed(),
                        "ZenS-Protocol-Version": "1.0",
                        "Idempotency-Key": "fixture",
                    }
                    response, _ = await asyncio.gather(
                        browser.post(
                            f"/zens/v1/proposals/{proposal.id}/execute",
                            headers=headers,
                            json=payload,
                        ),
                        worker(),
                    )
                    assert response.status_code == 200 and response.json()["status"] == "succeeded"
                    assert len(calls) == 2 and calls[1].startswith(b"POST /send")
                    replay = await browser.post(
                        f"/zens/v1/proposals/{proposal.id}/execute", headers=headers, json=payload
                    )
                    assert replay.status_code == 401 and len(calls) == 2
                    async with db.platform() as tx:
                        await tx.execute("UPDATE df.zens_link SET state='disabled' WHERE id=1")
                    headers["Authorization"] = "Bearer " + signed()
                    revoked = await browser.post(
                        f"/zens/v1/proposals/{proposal.id}/execute", headers=headers, json=payload
                    )
                    assert revoked.status_code == 401 and len(calls) == 2
        finally:
            await paired.aclose()

    run(with_db(migrated_db, body))
