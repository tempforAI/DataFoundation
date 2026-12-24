"""Real ASGI callback shell: authentication precedes dispatch, no phantom business success."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.api.errors import install_error_handlers
from datafoundation.bridge import protocol_health
from datafoundation.bridge.protocol import ProtocolContext, create_protocol_router
from datafoundation.clock import SYSTEM_CLOCK
from tests.bridge.test_sso_flow import Setup

pytestmark = pytest.mark.security


@pytest.mark.asyncio
async def test_protocol_health_mcp_and_action_fail_closed() -> None:
    setup = Setup()
    accepted: set[str] = set()

    async def current() -> bool:
        return True

    async def replay(tid: str, jti: str, purpose: str, exp: int) -> bool:
        assert tid == setup.tenant
        assert purpose in {"action", "cancel"}
        assert exp > setup.now.timestamp()
        if jti in accepted:
            return False
        accepted.add(jti)
        return True

    app = FastAPI()
    app.state.clock = SYSTEM_CLOCK
    install_error_handlers(app)
    app.include_router(protocol_health.router)
    app.include_router(
        create_protocol_router(ProtocolContext(setup.verify, setup.installed, replay, current))
    )
    catalog = setup.sign(
        "zens-call+jwt",
        setup.base(120)
        | {
            "aud": [setup.client_id],
            "cid": setup.client_id,
            "pur": "catalog",
            "sub": setup.account,
        },
    )
    tool = setup.sign(
        "zens-user+jwt",
        setup.base(120)
        | {
            "aud": ["zens-api", setup.client_id],
            "cid": setup.client_id,
            "pur": "tool",
            "tcl": "lookup",
            "scope": "records.read",
            "trn": str(uuid4()),
        },
    )
    action = setup.sign(
        "zens-user+jwt",
        setup.base(120)
        | {
            "aud": ["zens-api", setup.client_id],
            "cid": setup.client_id,
            "pur": "action",
            "act": "execute",
            "prv": "preview",
            "scope": "records.read",
        },
    )
    cancel = setup.sign(
        "zens-call+jwt",
        setup.base(120)
        | {
            "aud": [setup.client_id],
            "cid": setup.client_id,
            "pur": "cancel",
            "act": "cancel",
            "prv": "preview",
            "sub": setup.account,
        },
    )

    def headers(token: str, version: str = "1.0") -> dict[str, str]:
        return {"Authorization": "Bearer " + token, "ZenS-Protocol-Version": version}

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as browser:
            health = await browser.get("/zens/v1/health")
            assert health.status_code == 200 and health.json()["protocol"] == {
                "min": "1.0",
                "max": "1.0",
            }
            assert not setup.requests
            request: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": "zens-1",
                "method": "tools/list",
                "params": {},
            }
            assert (
                await browser.post("/zens/v1/mcp", headers=headers(catalog, "2.0"), json=request)
            ).status_code == 400
            assert (
                await browser.post("/zens/v1/mcp", headers=headers("invalid"), json=request)
            ).status_code == 401
            listing = await browser.post("/zens/v1/mcp", headers=headers(catalog), json=request)
            assert listing.json() == {"jsonrpc": "2.0", "id": "zens-1", "result": {"tools": []}}
            init = await browser.post(
                "/zens/v1/mcp",
                headers=headers(catalog),
                json=request
                | {"method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            )
            assert init.json()["result"]["protocolVersion"] == "2025-06-18"
            bad = await browser.post("/zens/v1/mcp", headers=headers(catalog), json=[request])
            assert bad.json()["error"]["code"] == -32600
            unknown = await browser.post(
                "/zens/v1/mcp", headers=headers(catalog), json=request | {"method": "unknown"}
            )
            assert unknown.json()["error"]["code"] == -32601
            call = request | {"method": "tools/call", "params": {"name": "lookup", "arguments": {}}}
            assert (
                await browser.post("/zens/v1/mcp", headers=headers(catalog), json=call)
            ).status_code == 401
            malformed = await browser.post(
                "/zens/v1/mcp", headers=headers(tool), json=call | {"params": {"name": "lookup"}}
            )
            assert malformed.json()["error"]["code"] == -32602
            wrong_params = await browser.post(
                "/zens/v1/mcp", headers=headers(catalog), json=request | {"params": []}
            )
            assert wrong_params.json()["error"]["code"] == -32602
            bad_json = await browser.post(
                "/zens/v1/mcp",
                headers=headers(catalog) | {"Content-Type": "application/json"},
                content=b'{"jsonrpc":"2.0","id":"x","id":"y"}',
            )
            assert bad_json.json()["error"]["code"] == -32600
            bad_init = await browser.post(
                "/zens/v1/mcp",
                headers=headers(catalog),
                json=request | {"method": "initialize", "params": {"protocolVersion": "bad"}},
            )
            assert bad_init.json()["error"]["code"] == -32602
            valid = await browser.post("/zens/v1/mcp", headers=headers(tool), json=call)
            assert valid.json()["result"]["isError"] is True
            assert (
                await browser.post(
                    "/zens/v1/mcp",
                    headers=headers(tool),
                    json=call | {"params": {"name": "other", "arguments": {}}},
                )
            ).status_code == 401
            execute = {"proposal_id": "synthetic", "confirmed_by": {"id": setup.user}}
            route = "/zens/v1/proposals/preview/execute"
            first = await browser.post(route, headers=headers(action), json=execute)
            assert first.status_code == 404 and first.json()["error"]["code"] == "preview_not_found"
            assert (
                await browser.post(route, headers=headers(action), json=execute)
            ).status_code == 401
            body = {"proposal_id": "synthetic", "reason": "cancelled"}
            wrong = await browser.post(
                "/zens/v1/proposals/other/cancel", headers=headers(cancel), json=body
            )
            assert wrong.status_code == 401
            cancelled = await browser.post(
                "/zens/v1/proposals/preview/cancel", headers=headers(cancel), json=body
            )
            assert (
                cancelled.status_code == 404
                and cancelled.json()["error"]["code"] == "preview_not_found"
            )
            assert (
                await browser.post(
                    "/zens/v1/proposals/preview/cancel", headers=headers(cancel), json=body
                )
            ).status_code == 401
    finally:
        await setup.client.aclose()
