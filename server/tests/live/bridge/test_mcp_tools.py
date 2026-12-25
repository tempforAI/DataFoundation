from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.actions.runs import Actions, Caller, Outcome, Preview
from datafoundation.api.errors import install_error_handlers
from datafoundation.bridge.protocol import ProtocolContext, create_protocol_router
from datafoundation.bridge.repository import LoginRepository
from datafoundation.bridge.tools.action import ActionPreview
from datafoundation.bridge.tools.service import Tools
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Secret
from datafoundation.store import Database, Row, Tx
from tests.bridge.test_sso_flow import Setup
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


class PreviewOnly:
    def __init__(self) -> None:
        self.previews = 0

    async def preview(self, action: Row, params: dict[str, Any], caller: Caller, tx: Tx) -> Preview:
        self.previews += 1
        return Preview(None)

    async def execute(
        self,
        action: Row,
        params: dict[str, Any],
        expected: int | None,
        idempotency_key: str,
        caller: Caller,
    ) -> Outcome:
        raise AssertionError("MCP must never execute")


def test_signed_mcp_real_policy_audit_scope_and_preview(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        viewer = await new_member(db, tenant, identity="member")
        other = await new_tenant(db)
        outsider = await new_member(db, other, identity="owner")
        installation = uuid4()
        source, action, dataset = uuid4(), uuid4(), uuid4()
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["secret"],
            "properties": {"secret": {"type": "string", "maxLength": 30, "x-df-sensitive": True}},
        }
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute(
                "UPDATE df.zens_installations SET installation_id=$1, "
                "scopes=ARRAY['agent.tools','agent.actions']",
                installation,
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id,
                   label,description) VALUES($1,$2,'raw','orders','lake','ducklake','upload',$3,
                   '订单','可发现订单')""",
                dataset,
                tenant,
                owner.user_id,
            )
            for i, (name, sensitivity) in enumerate(
                (("code", "public"), ("phone", "masked"), ("private_field", "secret")), 1
            ):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(tenant_id,dataset_id,ordinal,name,
                       logical_type,
                       engine_type,sensitivity) VALUES($1,$2,$3,$4,'string','VARCHAR',$5)""",
                    tenant,
                    dataset,
                    i,
                    name,
                    sensitivity,
                )
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id,
                   lifecycle,allow_actions)
                   VALUES($1,$2,'orders','Orders','http_api',2,$3,'enabled',true)""",
                source,
                tenant,
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.actions(id,tenant_id,key,name,description,source_id,target,
                   params_schema,confirm_template,enabled,agent_enabled,owner_id)
                   VALUES($1,$2,'ship','Ship','Synthetic fixture action',$3,$4::jsonb,$5::jsonb,
                   'Ship {{params.secret}}',true,true,$6)""",
                action,
                tenant,
                source,
                json.dumps({"kind": "http", "write_endpoint": "ship"}),
                json.dumps(schema),
                owner.user_id,
            )
        setup = Setup()
        setup.tenant, setup.user, setup.install = str(tenant), str(owner.user_id), str(installation)
        repo = LoginRepository(db)
        backend = PreviewOnly()
        master = Secret(random_key())
        await initialize_source_epoch(db, master)
        service = Actions(db, master, backend)
        tools = Tools(db, action_propose=ActionPreview(service))
        app = FastAPI()
        app.state.clock = SYSTEM_CLOCK
        install_error_handlers(app)

        async def current() -> bool:
            return True

        app.include_router(
            create_protocol_router(
                ProtocolContext(
                    setup.verify,
                    repo.installation_exists,
                    repo.claim_replay,
                    current,
                    tools=tools,
                )
            )
        )
        turn = str(uuid4())

        def token(name: str | None, user: str = setup.user, tid: str = setup.tenant) -> str:
            claims = setup.base(120) | {"sub": user, "tid": tid, "cid": setup.client_id}
            if name is None:
                return setup.sign(
                    "zens-call+jwt", claims | {"pur": "catalog", "aud": [setup.client_id]}
                )
            return setup.sign(
                "zens-user+jwt",
                claims
                | {
                    "aud": ["zens-api", setup.client_id],
                    "pur": "tool",
                    "tcl": name,
                    "scope": "records.read",
                    "trn": turn,
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:

            async def post(jwt: str, method: str, params: dict[str, Any]) -> httpx.Response:
                return await client.post(
                    "/zens/v1/mcp",
                    headers={
                        "Authorization": f"Bearer {jwt}",
                        "ZenS-Protocol-Version": "1.0",
                        "ZenS-Request-ID": str(uuid4()),
                    },
                    json={"jsonrpc": "2.0", "id": "fixture", "method": method, "params": params},
                )

            listed = await post(token(None), "tools/list", {})
            assert [x["name"] for x in listed.json()["result"]["tools"]] == [
                "catalog_search",
                "dataset_describe",
                "action_propose",
            ]
            catalog = await post(
                token("catalog_search"),
                "tools/call",
                {
                    "name": "catalog_search",
                    "arguments": {"query": "订单", "tenant_id": str(other)},
                    "_meta": {"zens/turn_id": str(uuid4()), "zens/tenant_id": str(other)},
                },
            )
            assert "raw.orders" in catalog.text and catalog.json()["result"]["isError"] is False
            describe = await post(
                token("dataset_describe"),
                "tools/call",
                {
                    "name": "dataset_describe",
                    "arguments": {"dataset": "raw.orders", "include_sample": True},
                },
            )
            assert "phone" in describe.text and "脱敏" in describe.text
            assert "private_field" not in describe.text
            denied = await post(
                token("dataset_describe", str(viewer.user_id)),
                "tools/call",
                {
                    "name": "dataset_describe",
                    "arguments": {"dataset": "raw.orders", "user_id": setup.user},
                },
            )
            assert (
                denied.json()["result"]["structuredContent"]["error"]["code"] == "dataset_not_found"
            )
            cross = await post(
                token("dataset_describe", str(outsider.user_id), str(other)),
                "tools/call",
                {"name": "dataset_describe", "arguments": {"dataset": "raw.orders"}},
            )
            assert cross.status_code == 401
            wrong = await post(
                token("catalog_search"),
                "tools/call",
                {"name": "dataset_describe", "arguments": {"dataset": "raw.orders"}},
            )
            assert wrong.status_code == 401
            actions_found = await post(
                token("catalog_search"),
                "tools/call",
                {"name": "catalog_search", "arguments": {"query": "Ship", "kinds": ["action"]}},
            )
            assert "动作 ship" in actions_found.text and "secret: string" in actions_found.text
            no_actions = await post(
                token("catalog_search", str(viewer.user_id)),
                "tools/call",
                {"name": "catalog_search", "arguments": {"query": "Ship", "kinds": ["action"]}},
            )
            assert "动作 ship" not in no_actions.text
            proposal = await post(
                token("action_propose"),
                "tools/call",
                {
                    "name": "action_propose",
                    "arguments": {
                        "action": "ship",
                        "params": {"secret": "fixture-secret"},
                        "reason": "合成操作",
                    },
                    "_meta": {"zens/trial": True},
                },
            )
            assert proposal.json()["result"]["_meta"]["zens/preview"]["summary"] == "Ship ***"
            assert "fixture-secret" not in proposal.text and backend.previews == 1
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval("SELECT count(*) FROM df.df_jobs WHERE kind='action_execute'")
                    == 0
                )
                row = await tx.fetchrow("SELECT trial,channel,turn_id,status FROM df.action_runs")
                assert row and row["trial"] and row["channel"] == "agent"
                assert str(row["turn_id"]) == turn and row["status"] == "pending_confirmation"
                audits = await tx.fetch(
                    "SELECT agent_turn_id,principal_id,tool_arguments FROM df.access_log"
                )
                assert len(audits) == 6
                assert all(str(row["agent_turn_id"]) == turn for row in audits)
                assert "fixture-secret" not in str(audits)
                await tx.execute("UPDATE df.zens_installations SET scopes=ARRAY['agent.tools']")
            assert "action_propose" not in (await post(token(None), "tools/list", {})).text
            blocked = await post(
                token("action_propose"),
                "tools/call",
                {
                    "name": "action_propose",
                    "arguments": {
                        "action": "ship",
                        "params": {"secret": "again"},
                        "reason": "合成操作",
                    },
                },
            )
            assert blocked.json()["result"]["isError"] is True and backend.previews == 1
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.zens_installations SET scopes=ARRAY['agent.tools','agent.actions'], "
                    "synced_at=clock_timestamp()-interval '16 minutes'"
                )
            stale_list = await post(token(None), "tools/list", {})
            assert stale_list.status_code == 401 and "tools" not in stale_list.json()
            stale_call = await post(
                token("catalog_search"),
                "tools/call",
                {"name": "catalog_search", "arguments": {"query": "订单"}},
            )
            assert stale_call.status_code == 401 and "result" not in stale_call.json()

        await setup.client.aclose()

    run(with_db(migrated_db, body))
