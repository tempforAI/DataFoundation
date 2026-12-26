from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.api.errors import install_error_handlers
from datafoundation.bridge.protocol import ProtocolContext, create_protocol_router
from datafoundation.bridge.tools.result import Output
from datafoundation.bridge.tools.service import Caller
from tests.bridge.test_sso_flow import Setup
from tests.bridge.tools.test_tool_contract import Harness


@pytest.mark.asyncio
async def test_verified_protocol_handoff_and_pair_rotation() -> None:
    setup = Setup()
    caller_seen: list[Caller] = []
    active = True

    class WireTools(Harness):
        async def query(self, caller: Caller, args: Any) -> Output:
            nonlocal active
            caller_seen.append(caller)
            if args["purpose"] == "rotate":
                active = False
            return Output("ok", columns=("code",), rows=(("x",),), total=1)

    async def current() -> bool:
        return active

    async def claim(*args: Any) -> bool:
        return False

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(
        create_protocol_router(
            ProtocolContext(setup.verify, setup.installed, claim, current, tools=WireTools())
        )
    )
    turn = str(uuid4())
    jwt = setup.sign(
        "zens-user+jwt",
        setup.base(120)
        | {
            "aud": ["zens-api", setup.client_id],
            "cid": setup.client_id,
            "pur": "tool",
            "tcl": "sql_query",
            "scope": "records.read authz.check",
            "trn": turn,
        },
    )
    cat = setup.sign(
        "zens-call+jwt",
        setup.base(120)
        | {
            "aud": [setup.client_id],
            "cid": setup.client_id,
            "pur": "catalog",
            "sub": setup.account,
        },
    )
    params = {
        "name": "sql_query",
        "arguments": {"sql": "SELECT 1", "purpose": "fixture", "user_id": str(uuid4())},
        "_meta": {
            "zens/turn_id": str(uuid4()),
            "zens/tenant_id": str(uuid4()),
            "zens/agent_version": True,
            "zens/trial": True,
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://df.test"
    ) as c:

        async def post(token: str, method: str, params: dict[str, Any]) -> httpx.Response:
            return await c.post(
                "/zens/v1/mcp",
                headers={"Authorization": f"Bearer {token}", "ZenS-Protocol-Version": "1.0"},
                json={"jsonrpc": "2.0", "id": "fixture", "method": method, "params": params},
            )

        catalog = await post(cat, "tools/list", {})
        assert "sql_query" in catalog.text and "api_fetch" not in catalog.text
        reply = await post(jwt, "tools/call", params)
        assert reply.json()["result"]["structuredContent"]["rows"] == [["x"]]
        received = caller_seen[0]
        assert received.tenant == UUID(setup.tenant) and received.user == UUID(setup.user)
        assert received.installation == UUID(setup.install) and received.turn == UUID(turn)
        assert received.client_id == UUID(setup.client_id) and received.trial
        assert received.version is None and received.scope == {"records.read", "authz.check"}
        assert received.exp == int(setup.now.timestamp()) + 120
        wrong = await post(jwt, "tools/call", params | {"name": "dataset_describe"})
        assert wrong.status_code == 401
        tampered = jwt[:-5] + ("a" if jwt[-5] != "a" else "b") + jwt[-4:]
        assert (await post(tampered, "tools/call", params)).status_code == 401
        rotated = await post(
            jwt, "tools/call", params | {"arguments": {"sql": "SELECT 1", "purpose": "rotate"}}
        )
        assert rotated.status_code == 401 and "structuredContent" not in rotated.text
    await setup.client.aclose()
