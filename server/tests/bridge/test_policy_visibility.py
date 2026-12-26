"""Policy callback uses a real signed service JWT and strict visibility protocol parser."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.runtime import BridgeRuntime, _TenantClient
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.config import Role, load_settings
from datafoundation.store import Database, Tx
from datafoundation.tenancy.provision import Installation
from tests.bridge.test_pairing_runtime import paired_fixture
from tests.bridge.test_sso_flow import Setup
from tests.support.env import base_env


class Gate:
    def __init__(self, tenant: UUID) -> None:
        self.tenant = tenant
        self.active = True
        self.calls: list[tuple[object, ...]] = []

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == self.tenant
        yield cast(Tx, self)

    async def fetchval(self, sql: str, *args: object) -> bool:
        assert "df.zens_installations" in sql and "authz.check" in sql
        self.calls.append(args)
        return self.active


class VisibilityWire:
    def __init__(self) -> None:
        self.setup = Setup()
        self.version = 4
        self.scope = "authz.check"
        self.fail = False
        self.calls = 0
        self.transport = httpx.MockTransport(self.respond)
        self.client = ZensClient("https://zens.test", transport=self.transport)

    def respond(self, request: httpx.Request) -> httpx.Response:
        s = self.setup
        if request.url.path == Endpoint.OAUTH_EXCHANGE.value:
            token = s.sign(
                "zens-sa+jwt",
                s.base(600)
                | {
                    "sub": s.account,
                    "aud": ["zens-api"],
                    "cid": s.client_id,
                    "scope": self.scope,
                },
            )
            return httpx.Response(
                200,
                json={
                    "access_token": token,
                    "token_type": "Bearer",
                    "expires_in": 600,
                    "installation_id": s.install,
                    "service_account_id": s.account,
                },
            )
        if request.url.path == Endpoint.AUTHZ_VISIBLE.value:
            self.calls += 1
            body = json.loads(request.content)
            assert body["user_id"] == s.user and body["mode"] == "list"
            if self.fail:
                return httpx.Response(503, json={"error": {"code": "zens_unavailable"}})
            return httpx.Response(
                200,
                json={
                    "mode": "list",
                    "object": body["object"],
                    "match": body["match"],
                    "authz_version": self.version,
                    "hidden_properties": ["secret"],
                    "unrestricted": False,
                    "items": [["synthetic-identity"]],
                    "next_cursor": None,
                },
            )
        return s.response(request)

    def bind(self, service: BridgeRuntime) -> None:
        s = self.setup
        install = Installation(UUID(s.install), UUID(s.account), scopes=("authz.check",))
        service._tenants[UUID(s.tenant)] = _TenantClient(
            install,
            self.client,
            ServiceTokenCache(
                self.client,
                s.verify,
                (s.client_id, "synthetic"),
                tenant_id=s.tenant,
                installation_id=s.install,
                account_id=s.account,
                now=lambda: s.now.timestamp(),
            ),
        )


@pytest.mark.asyncio
async def test_visibility_callback_scope_version_and_unavailable() -> None:
    wire = VisibilityWire()
    s = wire.setup
    tenant, user = UUID(s.tenant), UUID(s.user)
    gate = Gate(tenant)
    settings = load_settings(base_env(), Role.SERVER)
    clock = [0.0]
    service = BridgeRuntime(
        cast(Database, gate), settings, FastAPI(), None, visibility_now=lambda: clock[0]
    )
    try:
        with pytest.raises(BridgeError):
            await service.get_policy_visible(tenant, user, 4, "item", "identity")
        service.paired = paired_fixture(s, s.client)
        with pytest.raises(BridgeError):
            await service.get_policy_visible(tenant, user, 4, "item", "identity")
        wire.bind(service)
        gate.active = False
        with pytest.raises(BridgeError):
            await service.get_policy_visible(tenant, user, 4, "item", "identity")
        assert wire.calls == 0
        gate.active = True
        result = await service.get_policy_visible(tenant, user, 4, "item", "identity")
        assert result == (False, (("synthetic-identity",),), frozenset({"secret"}))
        assert gate.calls[-1] == (tenant, 4, UUID(s.install), UUID(s.account), user)
        before = wire.calls
        assert await service.get_policy_visible(tenant, user, 4, "item", "identity") == result
        assert wire.calls == before
        wire.version = 5
        clock[0] += 61
        with pytest.raises(BridgeError):
            await service.get_policy_visible(tenant, user, 4, "item", "identity")
        wire.version = 4
        wire.scope = "records.read"
        wire.bind(service)
        before = wire.calls
        with pytest.raises(BridgeError):
            await service.get_policy_visible(tenant, user, 4, "item", "identity")
        assert wire.calls == before
        wire.scope = "authz.check"
        wire.bind(service)
        wire.fail = True
        clock[0] += 61
        with pytest.raises(BridgeError):
            await service.get_policy_visible(tenant, user, 4, "item", "identity")
        with pytest.raises(BridgeError):
            await service.get_policy_visible(uuid4(), user, 4, "item", "identity")
    finally:
        await service.aclose()
