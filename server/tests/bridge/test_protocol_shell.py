"""Real ASGI callback shell: authentication precedes dispatch, no phantom business success."""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.actions.callbacks import ActionCallbacks
from datafoundation.api.errors import install_error_handlers
from datafoundation.bridge import protocol_health
from datafoundation.bridge.protocol import ProtocolContext, create_protocol_router
from datafoundation.bridge.tools.service import Caller, Tools
from datafoundation.clock import SYSTEM_CLOCK
from tests.bridge.test_sso_flow import Setup
from tests.support.apptest import StaticReadiness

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
    app.state.readiness = StaticReadiness()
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


@pytest.mark.asyncio
async def test_signed_protocol_boundaries_and_dispatch_receipts() -> None:
    """Actual signed local ASGI with explicit in-memory business handler receipts."""
    setup = Setup()
    accepted: set[str] = set()
    paired = True

    async def current() -> bool:
        return paired

    async def replay(tid: str, jti: str, purpose: str, exp: int) -> bool:
        assert tid == setup.tenant and purpose in {"action", "cancel"}
        assert exp > setup.now.timestamp()
        if jti in accepted:
            return False
        accepted.add(jti)
        return True

    class RecordedTools:
        result: dict[str, Any] = {"content": []}
        revoke = False
        calls: list[Caller] = []

        async def call(self, caller: Caller, arguments: dict[str, Any]) -> dict[str, Any]:
            nonlocal paired
            assert arguments == {}
            self.calls.append(caller)
            if self.revoke:
                paired = False
            return self.result

        async def list(self, tenant: UUID, installation: UUID) -> list[dict[str, str]]:
            assert str(tenant) == setup.tenant and str(installation) == setup.install
            return [{"name": "lookup"}]

    class RecordedAction:
        calls: list[tuple[str, str]] = []

        async def handle(
            self,
            purpose: str,
            claims: dict[str, Any],
            ref: str,
            body: dict[str, Any],
            request_id: UUID,
            zens_id: str,
            idempotency: str | None,
        ) -> dict[str, str]:
            assert claims["tid"] == setup.tenant and body["proposal_id"] == "synthetic"
            assert isinstance(request_id, UUID) and zens_id == "" and idempotency is None
            self.calls.append((purpose, ref))
            return {"status": "receipt"}

    tools, actions = RecordedTools(), RecordedAction()
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(
        create_protocol_router(
            ProtocolContext(
                setup.verify,
                setup.installed,
                replay,
                current,
                action_callbacks=cast(ActionCallbacks, actions),
                tools=cast(Tools, tools),
            )
        )
    )

    def token(purpose: str) -> str:
        claims = setup.base(120) | {"cid": setup.client_id, "pur": purpose}
        if purpose == "catalog":
            return setup.sign(
                "zens-call+jwt",
                claims
                | {
                    "aud": [setup.client_id],
                    "sub": setup.account,
                },
            )
        if purpose == "cancel":
            return setup.sign(
                "zens-call+jwt",
                claims
                | {
                    "aud": [setup.client_id],
                    "sub": setup.account,
                    "act": "cancel",
                    "prv": "preview",
                },
            )
        claims |= {"aud": ["zens-api", setup.client_id], "scope": "records.read"}
        if purpose == "tool":
            claims |= {"tcl": "lookup", "trn": str(uuid4())}
        else:
            assert purpose == "action"
            claims |= {"act": "execute", "prv": "preview"}
        return setup.sign("zens-user+jwt", claims)

    def headers(purpose: str) -> dict[str, str]:
        return {"Authorization": "Bearer " + token(purpose), "ZenS-Protocol-Version": "1.0"}

    mcp = "/zens/v1/mcp"
    listing = {"jsonrpc": "2.0", "id": "fixture", "method": "tools/list", "params": {}}
    call = listing | {"method": "tools/call", "params": {"name": "lookup", "arguments": {}}}
    action = "/zens/v1/proposals/preview/execute"
    cancel = "/zens/v1/proposals/preview/cancel"
    approved = {"proposal_id": "synthetic", "confirmed_by": {"id": setup.user}}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as browser:
            assert (await browser.post(mcp, headers=headers("catalog"), json=listing)).json()[
                "result"
            ] == {"tools": [{"name": "lookup"}]}
            # Bounded local validation: unsupported content type, invalid number,
            # overlong body and wrong ID/method types never reach either handler.
            for payload, mime in (
                (b"{}", "text/plain"),
                (b'{"jsonrpc":"2.0","id":"fixture","params":{"n":NaN}}', "application/json"),
                (b" " * (1024 * 1024 + 1), "application/json"),
            ):
                response = await browser.post(
                    mcp,
                    headers=headers("catalog")
                    | {
                        "Content-Type": mime,
                    },
                    content=payload,
                )
                assert response.json()["error"]["code"] == -32600
            for body in (listing | {"id": 1}, listing | {"id": "x" * 129}, listing | {"method": 7}):
                response = await browser.post(mcp, headers=headers("catalog"), json=body)
                assert response.json()["error"]["code"] == -32600
            assert (
                await browser.post(
                    mcp,
                    headers=headers("tool"),
                    json=call
                    | {
                        "params": {"name": 2, "arguments": {}},
                    },
                )
            ).json()["error"]["code"] == -32602
            assert (
                await browser.post(mcp, headers=headers("tool"), json=listing)
            ).status_code == 401
            assert tools.calls == [] and actions.calls == []

            for rpc, code, detail in (
                (-32602, -32602, "bad_request"),
                (-32603, -32603, "internal_error"),
            ):
                tools.result = {"rpc_error": rpc, "code": detail}
                response = await browser.post(mcp, headers=headers("tool"), json=call)
                assert response.json()["error"]["code"] == code
                assert response.json()["error"]["data"] == {"code": detail}
            assert len(tools.calls) == 2 and all(str(c.tenant) == setup.tenant for c in tools.calls)

            assert (
                await browser.post(
                    "/zens/v1/proposals/bad%20name/execute",
                    headers=headers("action"),
                    json=approved,
                )
            ).status_code == 400
            assert (
                await browser.post(
                    action,
                    headers=headers("action")
                    | {
                        "Content-Type": "application/json",
                    },
                    content=b"{",
                )
            ).status_code == 400
            assert (
                await browser.post(action, headers=headers("action"), json=[])
            ).status_code == 400
            assert (
                await browser.post(
                    action,
                    headers=headers("action"),
                    json=approved
                    | {
                        "confirmed_by": {"id": str(uuid4())},
                    },
                )
            ).status_code == 401
            assert (
                await browser.post(
                    cancel,
                    headers=headers("cancel"),
                    json={
                        "proposal_id": "synthetic",
                        "reason": "other",
                    },
                )
            ).status_code == 400
            assert actions.calls == []
            response = await browser.post(action, headers=headers("action"), json=approved)
            assert response.status_code == 200 and response.json() == {"status": "receipt"}
            response = await browser.post(
                cancel,
                headers=headers("cancel"),
                json={
                    "proposal_id": "synthetic",
                    "reason": "expired",
                },
            )
            assert response.status_code == 200 and actions.calls == [
                ("action", "preview"),
                ("cancel", "preview"),
            ]

            tools.result = {"content": [{"type": "text", "text": "synthetic result"}]}
            response = await browser.post(mcp, headers=headers("tool"), json=call)
            assert response.status_code == 200
            assert response.json() == {"jsonrpc": "2.0", "id": "fixture", "result": tools.result}
            assert len(tools.calls) == 3
            tools.revoke = True
            response = await browser.post(mcp, headers=headers("tool"), json=call)
            assert response.status_code == 401 and len(tools.calls) == 4
            assert "synthetic result" not in response.text
            assert (
                await browser.post(mcp, headers=headers("catalog"), json=listing)
            ).status_code == 401
    finally:
        await setup.client.aclose()
