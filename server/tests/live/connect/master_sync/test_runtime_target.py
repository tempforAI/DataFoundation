"""Actual coordinator + PG + installation-bound signed HTTP target; source and ZenS stub only."""

import json
from dataclasses import replace
from uuid import NAMESPACE_OID, UUID, uuid4, uuid5

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.runtime import BridgeRuntime, _TenantClient
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, load_settings
from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator
from datafoundation.connect.master_sync.target import target_factory
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.registry import Registry
from datafoundation.store import Database
from datafoundation.tenancy.provision import Installation
from tests.bridge.test_pairing_runtime import paired_fixture
from tests.bridge.test_sso_flow import Setup
from tests.connect.master_sync.test_master_sync import DOC, SPEC, T, U
from tests.live.connect.master_sync.test_coordinator import Source, seed
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch

pytestmark = [pytest.mark.live, pytest.mark.security]


async def seed_current_pair(db: Database, s: Setup) -> None:
    """Synthetic signed fixture must have real current DB authority as well."""
    async with db.platform() as tx:
        await tx.execute(
            """INSERT INTO df.zens_link(id,state,zens_url,client_id,issuer,protocol_version,
                   endpoints,timezone,scopes_allowed,manifest,base_url,web_origin,paired_at)
               VALUES(1,'paired','https://zens.test',$1,'zens','1.0','{}','UTC',
                   ARRAY['openid','ontology.read','records.write'],'{}',
                   'https://df.test','https://df.test',clock_timestamp())
               ON CONFLICT(id) DO UPDATE SET state='paired',client_id=EXCLUDED.client_id,
                   scopes_allowed=EXCLUDED.scopes_allowed,paired_at=clock_timestamp()""",
            UUID(s.client_id),
        )


@pytest.mark.parametrize("revoke_after_write", [False, True])
def test_real_pg_runtime_target_signed_scope_and_job(
    migrated_db: MetaDb, revoke_after_write: bool
) -> None:
    async def body(db: Database) -> None:
        await seed(db)
        settings = load_settings(base_env(), Role.SERVER)
        await initialize_source_epoch(db, settings.master_key)
        s = Setup()
        s.tenant, s.user = str(T), str(U)
        await seed_current_pair(db, s)
        installation, account = UUID(s.install), UUID(s.account)
        async with db.in_tenant(T) as tx:
            await tx.execute(
                """INSERT INTO df.zens_installations(tenant_id,installation_id,service_account_id,
                   status,scopes)
                   VALUES($1,$2,$3,'active',ARRAY['ontology.read','records.write'])""",
                T,
                installation,
                account,
            )
        remote: dict[str, str] = {}
        requests = 0

        async def respond(request: httpx.Request) -> httpx.Response:
            nonlocal requests
            if request.url.path == Endpoint.OAUTH_EXCHANGE.value:
                token = s.sign(
                    "zens-sa+jwt",
                    s.base(600)
                    | {
                        "sub": s.account,
                        "aud": ["zens-api"],
                        "cid": s.client_id,
                        "scope": "records.write ontology.read",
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
            if request.url.path == Endpoint.ONTOLOGY.value:
                return httpx.Response(200, json={"seq": 1, "doc": DOC})
            assert request.url.path == "/api/v1/open/object-types/item/records/upsert"
            requests += 1
            payload = json.loads(request.content)
            summary = {"created": 0, "updated": 0, "unchanged": 0, "failed": 0}
            results = []
            for i, item in enumerate(payload["items"]):
                code = item["data"]["code"]
                status = "unchanged" if code in remote else "created"
                remote[code] = str(uuid5(NAMESPACE_OID, code))
                summary[status] += 1
                results.append({"index": i, "status": status, "id": remote[code], "version": 1})
            if revoke_after_write:
                async with db.in_tenant(T) as tx:
                    await tx.execute(
                        "UPDATE df.zens_installations SET scopes=ARRAY['ontology.read']"
                    )
            return httpx.Response(200, json={"summary": summary, "results": results})

        client = ZensClient("https://zens.test", transport=httpx.MockTransport(respond))
        runtime = BridgeRuntime(db, settings, FastAPI(), paired_fixture(s, s.client))
        runtime._tenants[T] = _TenantClient(
            Installation(installation, account, scopes=("ontology.read", "records.write")),
            client,
            ServiceTokenCache(
                client,
                s.verify,
                (s.client_id, "synthetic"),
                tenant_id=s.tenant,
                installation_id=s.install,
                account_id=s.account,
                now=lambda: s.now.timestamp(),
            ),
        )
        try:
            source = Source()
            source.rows = [{"code": "one", "name": "One"}, {"code": "two", "name": "Two"}]
            service = MasterSyncCoordinator(db, target_factory(runtime.master_target), source)
            spec = replace(SPEC, batch_size=1) if revoke_after_write else SPEC
            await service.save(spec, U, {"type": "manual"})
            registry = Registry()
            service.register(registry)
            worker = Executor(
                db,
                registry,
                SYSTEM_CLOCK,
                worker_id="master-target:1",
                role="embedded",
                concurrency=1,
                tenant_limit=2,
            )
            created = await service.enqueue_run(T, U, spec.id)
            await worker.run_until_idle()
            if revoke_after_write:
                # The first real confirmed result/checkpoint survives the
                # subsequent scope loss; second batch never reaches the peer.
                assert len(remote) == 1 and requests == 1
                async with db.in_tenant(T) as tx:
                    row = await tx.fetchrow(
                        "SELECT status,sent,created,checkpoint,error_code "
                        "FROM df.master_sync_runs WHERE id=$1",
                        created.run_id,
                    )
                    assert row and row["status"] == "failed" and row["sent"] == row["created"] == 1
                    assert row["checkpoint"] is not None
                    assert row["error_code"] == "master_write_authority_lost"
                    assert await tx.fetchval("SELECT count(*) FROM df.master_sync_state") == 1
                with pytest.raises(BridgeError, match="permission_denied"):
                    await runtime.master_target(T)
                assert requests == 1
                return
            assert set(remote) == {"one", "two"} and requests == 1
            async with db.in_tenant(T) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT status FROM df.master_sync_runs WHERE id=$1", created.run_id
                    )
                    == "succeeded"
                )
            target = await runtime.master_target(T)
            async with db.in_tenant(T) as tx:
                await tx.execute("UPDATE df.zens_installations SET scopes=ARRAY['ontology.read']")
            with pytest.raises(BridgeError, match="permission_denied"):
                await target.upsert("item", "$identity", ({"code": "never"},))
            assert requests == 1 and "never" not in remote
            with pytest.raises(BridgeError):
                await runtime.master_target(uuid4())
        finally:
            await runtime.aclose()

    run(with_db(migrated_db, body))
