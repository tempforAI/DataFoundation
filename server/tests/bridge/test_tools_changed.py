"""Actual bounded tools.changed sender and change detector, no external network."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.actions.callbacks import ActionCallbacks
from datafoundation.actions.runs import Actions
from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.runtime import BridgeRuntime
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier
from datafoundation.config import Role, Settings, load_settings
from datafoundation.store import Database
from datafoundation.tenancy.provision import Installation
from tests.actions.test_callbacks import Memory
from tests.bridge.test_pairing_runtime import RecordingMeta, paired_fixture
from tests.bridge.test_sso_flow import Setup
from tests.support.env import base_env


@pytest.mark.security
@pytest.mark.asyncio
async def test_tools_changed_exact_empty_request_and_204_only() -> None:
    sent: list[httpx.Request] = []
    status, raw = 204, b""
    extra: dict[str, str] = {}

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, content=raw, headers=extra)

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(respond))
    try:
        invalid_requests: tuple[dict[str, Any], ...] = (
            {"body": None},
            {"body": {"extra": "unused"}},
            {"body": {}, "params": {"x": "unused"}},
            {"body": {}, "data": {"x": "unused"}},
            {"body": {}, "object_key": "unused"},
        )
        for kwargs in invalid_requests:
            with pytest.raises(BridgeError, match="invalid_request"):
                await client.request(Endpoint.TOOLS_CHANGED, bearer="synthetic", **kwargs)
        assert not sent
        assert await client.request(Endpoint.TOOLS_CHANGED, bearer="synthetic", body={}) == {}
        first = sent[0]
        assert str(first.url) == "https://zens.test/api/v1/open/tools/changed"
        assert first.method == "POST" and json.loads(first.content) == {}
        assert first.headers["Authorization"] == "Bearer synthetic"
        assert first.headers["ZenS-Protocol-Version"] == "1.0"
        status = 200
        raw = b"{}"
        with pytest.raises(BridgeError, match="invalid_response"):
            await client.request(Endpoint.TOOLS_CHANGED, bearer="synthetic", body={})
        status, raw = 204, b"x"
        with pytest.raises(BridgeError, match="invalid_response"):
            await client.request(Endpoint.TOOLS_CHANGED, bearer="synthetic", body={})
        status, raw, extra = 302, b"", {"Location": "https://third-party.invalid/"}
        with pytest.raises(BridgeError, match="remote_failure"):
            await client.request(Endpoint.TOOLS_CHANGED, bearer="synthetic", body={})
        status, raw, extra = 429, b"", {"Retry-After": "25"}
        with pytest.raises(BridgeError, match="retry_later"):
            await client.request(Endpoint.TOOLS_CHANGED, bearer="synthetic", body={})
        count = len(sent)
        with pytest.raises(BridgeError, match="retry_later"):
            await client.request(Endpoint.TOOLS_CHANGED, bearer="synthetic", body={})
        assert len(sent) == count
        assert all(r.url.host == "zens.test" for r in sent)
    finally:
        await client.aclose()


class LocalCatalogue(RecordingMeta):
    def __init__(self, tenant: UUID, scopes: tuple[str, ...]) -> None:
        super().__init__()
        self.tenant = tenant
        self.scopes = scopes
        self.active = True
        self.in_tx = 0
        self.platform_tx = 0
        self.global_allowed = True
        self.guard_results: list[bool] = []

    @asynccontextmanager
    async def in_tenant(self, tenant: Any) -> AsyncIterator[LocalCatalogue]:
        assert tenant == self.tenant
        self.in_tx += 1
        try:
            yield self
        finally:
            self.in_tx -= 1

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[LocalCatalogue]:
        self.platform_tx += 1
        try:
            yield self
        finally:
            self.platform_tx -= 1

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        assert self.in_tx and "SELECT i.scopes" in sql
        return {"scopes": list(self.scopes)} if self.active else None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "FROM df.zens_link" in sql:
            assert self.platform_tx and args[1] == ["agent.tools"]
            return self.global_allowed
        assert self.in_tx and "i.service_account_id" in sql and "i.scopes @>" in sql
        if self.guard_results:
            return self.guard_results.pop(0)
        return self.active


def _decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


@pytest.mark.security
@pytest.mark.asyncio
async def test_tools_changed_only_actual_catalog_changes_scope_and_retry() -> None:
    setup = Setup()
    setup.verify = TokenVerifier(
        JWKSCache(setup.client.jwks), setup.client_id, "df", now=lambda: setup.now.timestamp()
    )
    tenant = UUID(setup.tenant)
    install = Installation(UUID(setup.install), UUID(setup.account), scopes=("agent.tools",))
    db = LocalCatalogue(tenant, install.scopes)
    settings = load_settings(base_env(), Role.SERVER)
    requests: list[str] = []
    status = 204
    grant = "agent.tools agent.actions"

    def peer(request: httpx.Request) -> httpx.Response:
        assert db.in_tx == db.platform_tx == 0  # no sender DB txn spans HTTP
        assert request.url.host == "zens.test"
        if request.url.path == Endpoint.OAUTH_EXCHANGE.value:
            requests.append("token")
            assert json.loads(request.content) == {
                "grant_type": "client_credentials",
                "tenant_id": setup.tenant,
            }
            token = setup.sign(
                "zens-sa+jwt",
                setup.base(600)
                | {
                    "ext": "df",
                    "sub": setup.account,
                    "aud": ["zens-api"],
                    "cid": setup.client_id,
                    "scope": grant,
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
        requests.append("notice")
        raw_token = request.headers["Authorization"].removeprefix("Bearer ")
        head, payload, sig = raw_token.split(".")
        setup.key.public_key().verify(_decode(sig), (head + "." + payload).encode())
        claims = json.loads(_decode(payload))
        assert (claims["cid"], claims["tid"], claims["iid"], claims["sub"]) == (
            setup.client_id,
            setup.tenant,
            setup.install,
            setup.account,
        )
        assert "agent.tools" in claims["scope"].split()
        assert request.headers["ZenS-Protocol-Version"] == "1.0"
        assert json.loads(request.content) == {}
        return httpx.Response(status)

    def make(_: Settings) -> ZensClient:
        return ZensClient("https://zens.test", transport=httpx.MockTransport(peer))

    paired = paired_fixture(setup, setup.client)
    paired = replace(
        paired,
        protocol=replace(
            paired.protocol,
            action_callbacks=ActionCallbacks(cast(Actions, Memory())),
        ),
    )
    runtime = BridgeRuntime(cast(Database, db), settings, FastAPI(), paired, make=make)
    runtime.include_verified_protocol(paired)
    try:
        # Actual router catalogue contains two base tools initially.
        await runtime._notify_tools_changed(tenant, install, paired)
        assert requests == ["token", "notice"]
        digest = runtime._catalog_announced[tenant]
        await runtime._notify_tools_changed(tenant, install, paired)
        assert requests == ["token", "notice"]
        # Unrelated scope change does not change the actual catalogue.
        install = replace(install, scopes=("agent.tools", "org.read"))
        db.scopes = install.scopes
        await runtime._notify_tools_changed(tenant, install, paired)
        assert runtime._catalog_announced[tenant] == digest and len(requests) == 2
        # Agent actions scope adds the actual action tool and catalogue description;
        # prove a failed notification is not marked and cannot spin/retry immediately.
        install = replace(install, scopes=("agent.tools", "org.read", "agent.actions"))
        db.scopes = install.scopes
        status = 500
        await runtime._notify_tools_changed(tenant, install, paired)
        assert runtime._catalog_announced[tenant] == digest and len(requests) == 4
        await runtime._notify_tools_changed(tenant, install, paired)
        assert len(requests) == 4
        retry = runtime._catalog_retry[tenant]
        runtime._catalog_retry[tenant] = (*retry[:3], 0)
        status = 204
        await runtime._notify_tools_changed(tenant, install, paired)
        assert runtime._catalog_announced[tenant] != digest and len(requests) == 6

        # The cached global allowed tuple cannot override the current DB scope.
        runtime._forget_catalog_notice(tenant)
        db.global_allowed = False
        await runtime._notify_tools_changed(tenant, install, paired)
        assert len(requests) == 6 and tenant not in runtime._catalog_announced
        db.global_allowed = True
        # Current installation guard fails closed before or after exchange.
        db.guard_results = [False]
        await runtime._notify_tools_changed(tenant, install, paired)
        assert len(requests) == 6 and tenant not in runtime._catalog_announced
        db.guard_results = [True, False]
        await runtime._notify_tools_changed(tenant, install, paired)
        assert requests[-1] == "token" and len(requests) == 7
        assert tenant not in runtime._catalog_announced

        # Permission can change while the notice is in flight; a real 204
        # does not become a successful recorded digest after revocation.
        db.guard_results = [True, True, False]
        runtime._catalog_budget = 8
        await runtime._notify_tools_changed(tenant, install, paired)
        assert requests[-1] == "notice" and len(requests) == 9
        assert tenant not in runtime._catalog_announced

        # The actual signed token lacks agent.tools, so no notification.
        grant = "records.read"
        # A direct method test resets the per-cycle budget, just as refresh does.
        runtime._catalog_budget = 8
        await runtime._notify_tools_changed(tenant, install, paired)
        assert requests[-1] == "token" and len(requests) == 10
        assert tenant not in runtime._catalog_announced
        runtime._forget_catalog_notice(tenant)
        db.active = False
        await runtime._notify_tools_changed(tenant, install, paired)
        assert len(requests) == 10
        await runtime._notify_tools_changed(tenant, replace(install, status="disabled"), paired)
        assert len(requests) == 10
    finally:
        await runtime.aclose()
