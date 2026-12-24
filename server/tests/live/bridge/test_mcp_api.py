from __future__ import annotations

import asyncio
import ipaddress
import json
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.api.errors import install_error_handlers
from datafoundation.bridge.protocol import ProtocolContext, create_protocol_router
from datafoundation.bridge.repository import LoginRepository
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier
from datafoundation.bridge.tools.catalog import Catalog
from datafoundation.bridge.tools.readers import ApiReader
from datafoundation.bridge.tools.service import Tools
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, load_settings
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.http import transport
from datafoundation.connect.http.datasets import endpoint_binding
from datafoundation.gateway.api_fetch import ApiFetch
from datafoundation.store import Database
from tests.bridge.test_sso_flow import Setup
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_signed_mcp_realtime_http_policy(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        viewer = await new_member(db, tenant)
        source, dataset = uuid4(), uuid4()
        async with db.platform() as tx:
            client_id = await tx.fetchval("SELECT client_id FROM df.zens_link WHERE id=1")
        async with db.in_tenant(tenant) as tx:
            install = await tx.fetchval("SELECT installation_id FROM df.zens_installations")
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute(
                "UPDATE df.zens_installations SET scopes=ARRAY['agent.tools','openid']"
            )
        calls = 0

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal calls
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                assert b"GET /items" in request and b"sku=fixture" in request
                calls += 1
                payload = b'[{"phone":"13800001111","code":"ok","secret":"never-return"}]'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                    + f"Content-Length: {len(payload)}\r\n\r\n".encode()
                    + payload
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def pin(policy: EgressPolicy, host: str, requested: int) -> PinnedTarget:
            assert host == "fixture.test" and requested == port
            return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), requested)

        monkeypatch.setattr(transport, "pin_target", pin)
        names = ("code", "phone", "secret")
        spec = {
            "spec_version": 1,
            "base_url": f"http://fixture.test:{port}",
            "auth": {"type": "none"},
            "test_endpoint": "items",
            "read_endpoints": [
                {
                    "key": "items",
                    "name": "Items",
                    "method": "GET",
                    "path": "/items",
                    "realtime": {"enabled": True, "max_rows": 2},
                    "params": {
                        "type": "object",
                        "properties": {"sku": {"type": "string"}},
                        "required": ["sku"],
                        "additionalProperties": False,
                    },
                    "query": {"sku": "{{params.sku}}"},
                    "fields": [{"name": n, "path": "$." + n, "type": "string"} for n in names],
                }
            ],
        }
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,config,lifecycle,
                   owner_id,max_concurrency)
                   VALUES($1,$2,'api_fixture','API','http_api',$3::jsonb,'enabled',$4,2)""",
                source,
                tenant,
                json.dumps(spec),
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,source_id,physical,
                   origin,owner_id,label)
                   VALUES($1,$2,'api_fixture','items','api',$3,$5::jsonb,
                   'endpoint',$4,'接口数据')""",
                dataset,
                tenant,
                source,
                owner.user_id,
                json.dumps(endpoint_binding(spec, 1, "items")),
            )
            for i, (name, sensitivity) in enumerate(
                zip(names, ("public", "masked", "secret"), strict=True), 1
            ):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(tenant_id,dataset_id,ordinal,name,
                       logical_type,engine_type,sensitivity)
                       VALUES($1,$2,$3,$4,'string','VARCHAR',$5)""",
                    tenant,
                    dataset,
                    i,
                    name,
                    sensitivity,
                )
            await tx.execute(
                "UPDATE df.dataset_columns SET mask_fn='mask_phone' WHERE name='phone'"
            )
        setup = Setup()
        setup.now = SYSTEM_CLOCK.now()
        setup.client_id, setup.tenant, setup.install, setup.user = map(
            str, (client_id, tenant, install, owner.user_id)
        )
        verifier = TokenVerifier(JWKSCache(setup.client.jwks), str(client_id), "df")
        repo = LoginRepository(db)
        reader = ApiFetch(db, settings)
        tools = Tools(db, api_fetch=ApiReader(reader, Catalog(db, SYSTEM_CLOCK)))
        app = FastAPI()
        install_error_handlers(app)

        async def current() -> bool:
            return True

        app.include_router(
            create_protocol_router(
                ProtocolContext(
                    verifier, repo.installation_exists, repo.claim_replay, current, tools=tools
                )
            )
        )

        async with (
            server,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as http,
        ):

            async def fetch(
                user: str = setup.user,
                params: dict[str, str] | None = None,
                tool: str = "api_fetch",
            ) -> httpx.Response:
                token = setup.sign(
                    "zens-user+jwt",
                    setup.base(120)
                    | {
                        "ext": "df",
                        "aud": ["zens-api", str(client_id)],
                        "cid": str(client_id),
                        "sub": user,
                        "pur": "tool",
                        "tcl": tool,
                        "scope": "openid",
                        "trn": str(uuid4()),
                    },
                )
                return await http.post(
                    "/zens/v1/mcp",
                    headers={"Authorization": f"Bearer {token}", "ZenS-Protocol-Version": "1.0"},
                    json={
                        "jsonrpc": "2.0",
                        "id": "fixture",
                        "method": "tools/call",
                        "params": {
                            "name": tool,
                            "arguments": {
                                "dataset": "api_fixture.items",
                                "params": params if params is not None else {"sku": "fixture"},
                            },
                        },
                    },
                )

            description = await fetch(tool="dataset_describe")
            assert "sku: string 必填" in description.text and "fixture.test" not in description.text
            assert calls == 0
            success = await fetch()
            assert success.json()["result"]["structuredContent"]["rows"] == [["ok", "138****1111"]]
            assert "secret" not in success.text and "never-return" not in success.text
            assert "result.r" not in success.text and calls == 1
            denied = await fetch(str(viewer.user_id))
            assert (
                denied.json()["result"]["structuredContent"]["error"]["code"] == "dataset_not_found"
            )
            invalid = await fetch(params={})
            assert (
                invalid.json()["result"]["structuredContent"]["error"]["code"]
                == "api_params_invalid"
            )
            assert calls == 1
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.agent_results") == 0
                await tx.execute("UPDATE df.zens_installations SET scopes=ARRAY['openid']")
            assert (await fetch()).json()["result"]["isError"] is True
            assert calls == 1
        await setup.client.aclose()

    run(with_db(migrated_db, body))
