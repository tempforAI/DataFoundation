from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest

from datafoundation.actions.params import ActionFailure
from datafoundation.actions.runs import Actions, Caller, Outcome, Preview
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Secret
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database, Row, Tx
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant


class SyntheticBackend:
    def __init__(self) -> None:
        self.previews = 0
        self.executions = 0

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
        self.executions += 1
        assert params["private_code"] == "fixture-secret"
        return Outcome("succeeded", http_status=200)


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("06:C-34")
@pytest.mark.req("06:C-36a")
def test_action_state_machine_real_pg_no_external_writes(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        user = await new_member(db, tenant, identity="owner")
        other = await new_tenant(db)
        outsider = await new_member(db, other, identity="owner")
        for t in (tenant, other):
            async with db.in_tenant(t) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        source, action = uuid4(), uuid4()
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["order", "private_code"],
            "properties": {
                "order": {"type": "string", "maxLength": 20},
                "private_code": {"type": "string", "maxLength": 30, "x-df-sensitive": True},
            },
        }
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id,
                    lifecycle,allow_actions)
                    VALUES($1,$2,'orders','Orders','http_api',2,$3,'enabled',true)""",
                source,
                tenant,
                user.user_id,
            )
            await tx.execute(
                """INSERT INTO df.actions(id,tenant_id,key,name,description,source_id,target,
                    params_schema,
                    confirm_template,enabled,agent_enabled,owner_id)
                    VALUES($1,$2,'ship','Ship','Synthetic fixture action',$3,$4::jsonb,$5::jsonb,
                    'Ship {{params.order}} code {{params.private_code}}',true,true,$6)""",
                action,
                tenant,
                source,
                json.dumps({"kind": "http", "write_endpoint": "ship"}),
                json.dumps(schema),
                user.user_id,
            )
        backend = SyntheticBackend()
        master = Secret(random_key())
        await initialize_source_epoch(db, master)
        service = Actions(db, master, backend)
        caller = Caller(tenant, user.user_id, "web", uuid4())
        wrong = Caller(other, outsider.user_id, "web", uuid4())

        def params(order: str) -> dict[str, Any]:
            return {"order": order, "private_code": "fixture-secret"}

        preview = await service.propose(caller, action, params("a"))
        assert preview.status == "pending_confirmation" and preview.summary == "Ship a code ***"
        assert backend.previews == 1 and backend.executions == 0
        assert (await service.propose(caller, action, params("a"))).id == preview.id
        assert backend.previews == 1
        async with db.in_tenant(tenant) as tx:
            row = await tx.fetchrow(
                "SELECT params_masked::text,params_secret_id FROM df.action_runs WHERE id=$1",
                preview.id,
            )
            assert row and json.loads(row["params_masked"])["private_code"] == "***"
            sealed = await tx.fetchval(
                "SELECT ciphertext FROM df.sealed_secrets WHERE id=$1", row["params_secret_id"]
            )
            assert b"fixture-secret" not in sealed
        with pytest.raises(ActionFailure, match="action_run_not_found"):
            await service.confirm(wrong, preview.id, confirm_irreversible=True)
        assert (
            await service.confirm(caller, preview.id, confirm_irreversible=True)
        ).status == "running"
        assert (
            await service.confirm(caller, preview.id, confirm_irreversible=True)
        ).status == "running"
        assert backend.executions == 0
        registry = Registry()
        service.register(registry)
        assert set(registry.claimable(embedded=True)) == {"action_execute", "action_expire"}
        job = await claim(db, ("action_execute",), 2, "fixture-worker")
        assert job and job.target_id == preview.id
        entry = registry.get("action_execute")
        assert entry
        ctx = JobContext(db, job, SYSTEM_CLOCK)
        result = await entry.handler(ctx)
        assert result == {"status": "succeeded"} and backend.executions == 1
        assert await entry.handler(ctx) == {"status": "succeeded"}
        assert backend.executions == 1
        async with db.in_tenant(tenant) as tx:
            assert await finish(tx, job, "done", result=result)
        assert (
            await service.confirm(caller, preview.id, confirm_irreversible=True)
        ).status == "succeeded"
        with pytest.raises(ActionFailure, match="action_duplicate"):
            await service.propose(caller, action, params("a"))
        # Agent trials have a second-side guard and no execution job.
        agent = Caller(tenant, user.user_id, "agent", uuid4(), turn=uuid4(), trial=True)
        trial = await service.propose(agent, action, params("b"))
        assert (await service.confirm(agent, trial.id)).status == "canceled"
        # Simulated process crash after marker: never dispatch again.
        crash = await service.propose(caller, action, params("c"))
        await service.confirm(caller, crash.id, confirm_irreversible=True)
        job = await claim(db, ("action_execute",), 2, "fixture-worker")
        assert job
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.action_runs SET started_at=clock_timestamp() WHERE id=$1", crash.id
            )
        assert await entry.handler(JobContext(db, job, SYSTEM_CLOCK)) == {"status": "unknown"}
        assert backend.executions == 1
        # Config changes after the preview invalidate the frozen action.
        changed = await service.propose(caller, action, params("d"))
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.sources SET config_version=config_version+1 WHERE id=$1", source
            )
        assert (
            await service.confirm(caller, changed.id, confirm_irreversible=True)
        ).code == "action_changed"
        expired = await service.propose(caller, action, params("e"))
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.action_runs SET expires_at=clock_timestamp()-interval '1 second' "
                "WHERE id=$1",
                expired.id,
            )
            await tx.execute(
                "UPDATE df.df_jobs SET run_at=clock_timestamp() WHERE kind='action_expire' "
                "AND target_id=$1",
                expired.id,
            )
        expiry = await claim(db, ("action_expire",), 2, "fixture-worker")
        assert expiry and expiry.target_id == expired.id
        exp = registry.get("action_expire")
        assert exp
        assert await exp.handler(JobContext(db, expiry, SYSTEM_CLOCK)) == {"expired": 1}
        assert (
            await service.confirm(caller, expired.id, confirm_irreversible=True)
        ).status == "expired"
        cancelled = await service.propose(caller, action, params("f"))
        assert (await service.cancel(caller, cancelled.id)).status == "canceled"
        assert backend.executions == 1

    run(with_db(migrated_db, body))
