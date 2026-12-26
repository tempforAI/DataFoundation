import asyncio
import csv
import io
from typing import Any
from uuid import UUID, uuid4

import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, load_settings
from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator, SourceRead
from datafoundation.connect.master_sync.mapping import ValidatedMapping
from datafoundation.connect.master_sync.routes import create_master_router
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.registry import Registry
from datafoundation.policy.decision import PolicyPrincipal
from datafoundation.store import Database
from tests.live.connect.master_sync.test_coordinator import Source, Target
from tests.support.apptest import Client, StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb
from tests.support.tenants import Member, new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


class PageSource(Source):
    def __init__(self, tenant: UUID, dataset: UUID, user: UUID) -> None:
        super().__init__()
        self.tenant, self.dataset, self.user = tenant, dataset, user
        self.rows = [{"code": "asset-1", "name": "Asset"}, {"code": None, "name": "Invalid"}]

    async def read(self, mapping: ValidatedMapping, owner: PolicyPrincipal) -> SourceRead:
        assert mapping.spec.tenant_id == self.tenant and owner.user_id == self.user
        return SourceRead(self.tenant, self.dataset, list(self.rows), "UTC", True)


@pytest.mark.parametrize("mounted", [False, True])
def test_master_sync_pages_with_real_guard_and_queue(migrated_db: MetaDb, mounted: bool) -> None:
    loop = asyncio.new_event_loop()
    db = loop.run_until_complete(
        Database.open(migrated_db.app_secret, max_size=3, application_name="df-test-master-pages")
    )
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, DF_PUBLIC_URL="http://df.test"), Role.SERVER
    )

    async def seed() -> tuple[Member, Member, Member, UUID]:
        tid, other = await new_tenant(db), await new_tenant(db)
        owner, member, outsider = (
            await new_member(db, tid, identity="owner"),
            (await new_member(db, tid)),
            await new_member(db, other, identity="owner"),
        )
        for t in (tid, other):
            async with db.in_tenant(t) as tx:
                await tx.execute("UPDATE df.tenants SET org_authz_version=1")
        ds = uuid4()
        async with db.in_tenant(tid) as tx:
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                   VALUES($1,$2,'raw','assets','lake','ducklake','upload',$3)""",
                ds,
                tid,
                owner.user_id,
            )
            for i, name in enumerate(("code", "name"), 1):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                       logical_type,engine_type,sensitivity)
                       VALUES($1,$2,$3,$4,$5,'string','VARCHAR','public')""",
                    uuid4(),
                    tid,
                    ds,
                    i,
                    name,
                )
        return owner, member, outsider, ds

    owner, member, outsider, ds = loop.run_until_complete(seed())
    source = PageSource(owner.tenant_id, ds, owner.user_id)
    target = Target()
    target.crashed = True

    async def factory(tenant: UUID) -> Target:
        assert tenant == owner.tenant_id
        return target

    coordinator = MasterSyncCoordinator(db, factory, source)
    app = create_app(
        settings,
        db,
        StaticReadiness(),
        routers=[create_master_router() if mounted else create_master_router(coordinator)],
    )
    if mounted:
        app.state.master_sync_coordinator = coordinator
        app.state.master_sync_available = False
    client = Client(app, loop)

    def auth(p: Member, csrf: bool = True) -> dict[str, Any]:
        return {
            "cookies": {"df_session": p.token, "df_csrf": "csrf"},
            "headers": {"X-CSRF-Token": "csrf"} if csrf else {},
        }

    try:
        body = {
            "key": "asset_sync",
            "name": "Asset sync",
            "source_dataset_id": str(ds),
            "object_type": "item",
            "identity": {"mode": "identity", "parts": [{"property": "code", "column": "code"}]},
            "fields": [{"property": "name", "column": "name"}],
            "schedule": {"type": "manual"},
            "enabled": True,
        }
        assert client.post("/api/v1/master-syncs", json=body).status_code == 401
        assert (
            client.post("/api/v1/master-syncs", json=body, **auth(owner, False)).status_code == 403
        )
        assert client.post("/api/v1/master-syncs", json=body, **auth(member)).status_code == 403
        if mounted:
            denied = client.post("/api/v1/master-syncs", json=body, **auth(owner))
            assert denied.status_code == 409 and denied.json()["error"]["code"] == "worker_required"

            async def fixture_ready() -> bool:
                return True

            app.state.master_sync_available = fixture_ready
        openapi = app.openapi()
        paths = openapi["paths"]
        assert paths["/api/v1/master-syncs"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]["$ref"].endswith("/MasterSyncList")
        assert (
            paths["/api/v1/master-syncs/{mapping_id}/runs/{run_id}/problems.csv"]["get"][
                "responses"
            ]["200"]["content"]["text/csv"]["schema"]["format"]
            == "binary"
        )
        made = client.post("/api/v1/master-syncs", json=body, **auth(owner))
        assert made.status_code == 201, made.text
        mid = made.json()["id"]
        assert client.get(f"/api/v1/master-syncs/{mid}", **auth(outsider)).status_code == 404
        assert client.get("/api/v1/master-syncs", **auth(owner)).json()["total"] == 1
        edited = {k: v for k, v in body.items() if k != "key"} | {"name": "Renamed"}
        assert (
            client.request(
                "PUT", f"/api/v1/master-syncs/{mid}", json=edited, **auth(owner)
            ).status_code
            == 200
        )
        queued = client.post(f"/api/v1/master-syncs/{mid}/run", json={"full": False}, **auth(owner))
        assert queued.status_code == 202, queued.text
        rid = queued.json()["run_id"]
        assert client.delete(f"/api/v1/master-syncs/{mid}", **auth(owner)).status_code == 409
        registry = Registry()
        coordinator.register(registry)
        worker = Executor(
            db,
            registry,
            SYSTEM_CLOCK,
            worker_id="master-page:1",
            role="embedded",
            concurrency=1,
            tenant_limit=2,
        )
        client.run(worker.run_until_idle())
        assert target.remote == {"asset-1"}
        runs = client.get(f"/api/v1/master-syncs/{mid}/runs", **auth(owner)).json()
        assert runs["items"][0]["status"] == "succeeded"
        assert "source_fingerprint" not in runs["items"][0]
        problem = client.get(f"/api/v1/master-syncs/{mid}/runs/{rid}/problems.csv", **auth(owner))
        assert problem.status_code == 200 and problem.content.startswith(b"\xef\xbb\xbf")
        assert b"identity_incomplete" in problem.content
        assert problem.headers["cache-control"] == "no-store"

        async def adversarial_history() -> None:
            async with db.in_tenant(owner.tenant_id) as tx:
                assert await tx.fetchval(
                    "SELECT source_fingerprint IS NOT NULL FROM df.master_sync_runs WHERE id=$1",
                    UUID(rid),
                )
                for seq, raw, prop, code, message in (
                    (
                        4998,
                        "  \n\ufeff=RAW_SECRET",
                        " \n=EVIL_PROPERTY",
                        " =EVIL_CODE",
                        "RAW_MESSAGE",
                    ),
                    (4999, "01" * 32, "code", "identity_incomplete", "SENSITIVE_MESSAGE"),
                ):
                    await tx.execute(
                        """INSERT INTO df.master_sync_problems(tenant_id,run_id,seq,row_number,
                           identity_value,property,code,message) VALUES($1,$2,$3,4,$4,$5,$6,$7)""",
                        owner.tenant_id,
                        UUID(rid),
                        seq,
                        raw,
                        prop,
                        code,
                        message,
                    )

        client.run(adversarial_history())
        redacted = client.get(f"/api/v1/master-syncs/{mid}/runs/{rid}/problems.csv", **auth(owner))
        assert redacted.status_code == 200 and redacted.headers["cache-control"] == "no-store"
        rows = list(csv.reader(io.StringIO(redacted.content.decode("utf-8-sig"))))
        assert ["4", "", "", "mapping_invalid", "mapping_invalid"] in rows
        assert ["4", "01" * 32, "code", "identity_incomplete", "identity_incomplete"] in rows
        assert not any(
            value in redacted.text
            for value in (
                "RAW_SECRET",
                "EVIL_PROPERTY",
                "EVIL_CODE",
                "RAW_MESSAGE",
                "SENSITIVE_MESSAGE",
            )
        )

        assert client.delete(f"/api/v1/master-syncs/{mid}", **auth(owner)).status_code == 204
        assert target.remote == {"asset-1"}
    finally:
        client.run(db.close())
        client.close()
