from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.actions.callbacks import ActionCallbacks
from datafoundation.actions.runs import Actions, Caller
from datafoundation.api.errors import install_error_handlers
from datafoundation.bridge.protocol import ProtocolContext, create_protocol_router
from datafoundation.bridge.repository import LoginRepository
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Secret
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext
from datafoundation.store import Database
from tests.bridge.test_sso_flow import Setup
from tests.live.actions.test_runs_live import SyntheticBackend
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("11:11-23")
def test_signed_callbacks_real_pg_replay_and_terminal_mapping(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        setup = Setup()
        setup.tenant = str(tenant)
        setup.user = str(owner.user_id)
        try:
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
                source, action = uuid4(), uuid4()
                await tx.execute(
                    """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id,
                        lifecycle,allow_actions)
                        VALUES($1,$2,'orders','Orders','http_api',2,$3,'enabled',true)""",
                    source,
                    tenant,
                    owner.user_id,
                )
                schema = {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["private_code"],
                    "properties": {
                        "private_code": {"type": "string", "maxLength": 30, "x-df-sensitive": True}
                    },
                }
                await tx.execute(
                    """INSERT INTO df.actions(id,tenant_id,key,name,description,source_id,target,
                        params_schema,confirm_template,enabled,agent_enabled,owner_id)
                        VALUES($1,$2,'ship','Ship','Synthetic fixture action',$3,
                        $4::jsonb,$5::jsonb,
                        'Ship {{params.private_code}}',true,true,$6)""",
                    action,
                    tenant,
                    source,
                    json.dumps({"kind": "http", "write_endpoint": "ship"}),
                    json.dumps(schema),
                    owner.user_id,
                )
            backend = SyntheticBackend()
            master = Secret(random_key())
            await initialize_source_epoch(db, master)
            service = Actions(db, master, backend)
            adapter = ActionCallbacks(service, wait_seconds=0)

            async def current() -> bool:
                return True

            app = FastAPI()
            install_error_handlers(app)
            app.include_router(
                create_protocol_router(
                    ProtocolContext(
                        setup.verify,
                        setup.installed,
                        LoginRepository(db).claim_replay,
                        current,
                        adapter,
                    )
                )
            )
            caller = Caller(tenant, owner.user_id, "agent", uuid4(), turn=uuid4())
            first = await service.propose(caller, action, {"private_code": "fixture-secret"})

            def token(ref: str, purpose: str = "action") -> str:
                if purpose == "action":
                    return setup.sign(
                        "zens-user+jwt",
                        setup.base(120)
                        | {
                            "aud": ["zens-api", setup.client_id],
                            "cid": setup.client_id,
                            "pur": "action",
                            "act": "execute",
                            "prv": ref,
                            "scope": "records.read",
                        },
                    )
                return setup.sign(
                    "zens-call+jwt",
                    setup.base(120)
                    | {
                        "aud": [setup.client_id],
                        "cid": setup.client_id,
                        "pur": "cancel",
                        "act": "cancel",
                        "prv": ref,
                        "sub": setup.account,
                    },
                )

            def headers(value: str) -> dict[str, str]:
                return {
                    "Authorization": "Bearer " + value,
                    "ZenS-Protocol-Version": "1.0",
                    "Idempotency-Key": "proposal",
                }

            confirm: dict[str, Any] = {
                "proposal_id": "proposal",
                "tool": "action_propose",
                "confirmed_by": {"id": setup.user, "name": "Synthetic"},
                "confirmed_at": "2026-12-24T10:00:00Z",
            }
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as client:
                path = f"/zens/v1/proposals/{first.id}/execute"
                jwt = token(str(first.id))
                wrong = await client.post(path, headers=headers(token(str(uuid4()))), json=confirm)
                assert wrong.status_code == 401
                for invalid, expected in (
                    ({**confirm, "params": {"private_code": "must-not-run"}}, 400),
                    ({**confirm, "arguments": {"private_code": "must-not-run"}}, 400),
                    ({**confirm, "target": "other"}, 400),
                    ({**confirm, "scope": "rebound"}, 400),
                    ({**confirm, "confirmed_by": {"id": str(uuid4()), "name": "Spoof"}}, 401),
                    (
                        {
                            **confirm,
                            "confirmed_by": {**confirm["confirmed_by"], "user_id": str(uuid4())},
                        },
                        401,
                    ),
                    ({**confirm, "future_optional": {"value": "nul\x00value"}}, 422),
                ):
                    invalid_reply = await client.post(
                        path, headers=headers(token(str(first.id))), json=invalid
                    )
                    assert invalid_reply.status_code == expected
                duplicate = json.dumps(confirm)[:-1] + ', "tool": "action_propose"}'
                assert (
                    await client.post(
                        path,
                        headers=headers(token(str(first.id)))
                        | {"Content-Type": "application/json"},
                        content=duplicate,
                    )
                ).status_code == 400
                oversized = b'{"future_optional":"' + b"x" * (1024 * 1024) + b'"}'
                assert (
                    await client.post(
                        path,
                        headers=headers(token(str(first.id)))
                        | {"Content-Type": "application/json"},
                        content=oversized,
                    )
                ).status_code == 400
                deep: object = "leaf"
                for _ in range(65):
                    deep = [deep]
                assert (
                    await client.post(
                        path,
                        headers=headers(token(str(first.id))),
                        json={**confirm, "future_optional": deep},
                    )
                ).status_code == 400
                assert (await service.status(tenant, first.id)).status == "pending_confirmation"
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.df_jobs "
                            "WHERE kind='action_execute' AND target_id=$1",
                            first.id,
                        )
                        == 0
                    )
                future = {
                    **confirm,
                    "future_optional": {"text": "not-persisted"},
                    "confirmed_by": {**confirm["confirmed_by"], "display_hint": "not-persisted"},
                }
                accepted = await client.post(path, headers=headers(jwt), json=future)
                assert accepted.status_code == 200 and accepted.json()["status"] == "running"
                async with db.in_tenant(tenant) as tx:
                    row = await tx.fetchrow(
                        "SELECT confirmed_by,external_ref,params_masked "
                        "FROM df.action_runs WHERE id=$1",
                        first.id,
                    )
                    assert row is not None and row["confirmed_by"] == owner.user_id
                    assert row["external_ref"] == "proposal"
                    assert "not-persisted" not in str(row["params_masked"])
                    assert "must-not-run" not in str(row["params_masked"])
                assert (
                    await client.post(path, headers=headers(jwt), json=confirm)
                ).status_code == 401
                job = await claim(db, ("action_execute",), 2, "callback-fixture")
                assert job and job.target_id == first.id
                result = await service.execute_job(JobContext(db, job, SYSTEM_CLOCK))
                async with db.in_tenant(tenant) as tx:
                    await finish(tx, job, "done", result=result)
                final = await client.post(path, headers=headers(token(str(first.id))), json=confirm)
                assert final.status_code == 200 and final.json()["status"] == "succeeded"
                assert final.json()["completed_at"] is not None
                assert backend.executions == 1
                trial = await service.propose(
                    Caller(tenant, owner.user_id, "agent", uuid4(), turn=uuid4(), trial=True),
                    action,
                    {"private_code": "other-fixture"},
                )
                cancel_path = f"/zens/v1/proposals/{trial.id}/cancel"
                cancel: dict[str, Any] = {"proposal_id": "proposal", "reason": "cancelled"}
                forbidden_cancel = await client.post(
                    cancel_path,
                    headers=headers(token(str(trial.id), "cancel")),
                    json={**cancel, "target": "must-not-run"},
                )
                assert forbidden_cancel.status_code == 400
                assert (await service.status(tenant, trial.id)).status == "pending_confirmation"
                cancel |= {"future_optional": {"note": "not-persisted"}}
                for _ in range(2):
                    reply = await client.post(
                        cancel_path, headers=headers(token(str(trial.id), "cancel")), json=cancel
                    )
                    assert reply.status_code == 200 and reply.json()["status"] == "cancelled"
                closed = await client.post(
                    f"/zens/v1/proposals/{trial.id}/execute",
                    headers=headers(token(str(trial.id))),
                    json=confirm,
                )
                assert (
                    closed.status_code == 409 and closed.json()["error"]["code"] == "preview_closed"
                )
                missing = uuid4()
                reply = await client.post(
                    f"/zens/v1/proposals/{missing}/execute",
                    headers=headers(token(str(missing))),
                    json=confirm,
                )
                assert reply.status_code == 404
        finally:
            await setup.client.aclose()

    run(with_db(migrated_db, body))
