"""Real PG file upload/landing -> locked native source -> signed target worker."""

import json
from dataclasses import replace
from pathlib import Path
from uuid import NAMESPACE_OID, uuid4, uuid5

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.api.app import create_app
from datafoundation.api.export_openapi import PAGE_ROUTERS
from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.runtime import BridgeRuntime, _TenantClient
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect.files import routes as file_routes
from datafoundation.connect.files.task import register
from datafoundation.connect.master_sync.admission import FileAdmissionReader
from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator, SourceRead
from datafoundation.connect.master_sync.file_reader import FileSourceReader, Limits
from datafoundation.connect.master_sync.mapping import MappingError, ValidatedMapping
from datafoundation.connect.master_sync.target import target_factory
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.decision import PolicyPrincipal
from datafoundation.store import Database
from datafoundation.store.sealing import CANARY_NAME
from datafoundation.tenancy.provision import Installation
from tests.bridge.test_pairing_runtime import paired_fixture
from tests.bridge.test_sso_flow import Setup
from tests.connect.master_sync.test_master_sync import DOC, SPEC
from tests.live.connect.master_sync.test_runtime_target import seed_current_pair
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_actual_file_reader_complete_or_zero_external_write(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    for part in ("incoming", "files", "tmp/worker", "extensions"):
        (root / part).mkdir(parents=True)
    loaded = load_settings(
        base_env(
            db_url=migrated_db.app_dsn,
            admin_url=migrated_db.owner_dsn,
            DF_ENGINE_MEMORY_BUDGET="1GiB",
        ),
        Role.SERVER,
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})
    worker_settings = WorkerSnapshotSettings(root, root / "extensions", 256, 1, 1024)

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        (root / "files" / str(tenant)).mkdir()
        (root / "tmp" / "worker" / str(tenant)).mkdir()
        source_id = uuid4()
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                   VALUES($1,$2,'samples','Sample','file',1,$3)""",
                source_id,
                tenant,
                owner.user_id,
            )
            await tx.execute(
                "UPDATE df.zens_installations SET scopes=ARRAY['ontology.read','records.write']"
            )
            installation = await tx.fetchrow(
                "SELECT installation_id,service_account_id FROM df.zens_installations"
            )
            assert installation is not None
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.df_worker_heartbeats(worker_id,host,role,version,
                   started_at,beat_at)
                   VALUES('file-master','fixture','worker','test',clock_timestamp(),clock_timestamp())"""
            )
        files = Registry()
        register(files, root, root / "extensions")
        entry = files.get("file_ingest")
        assert entry is not None

        async def file_job() -> None:
            job = await claim(db, ("file_ingest",), 2, "file-master")
            assert job is not None
            result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
            async with db.in_tenant(tenant) as tx:
                assert await finish(tx, job, "done", result=result)

        hdr = {
            "cookie": f"__Host-df_session={owner.token}; __Host-df_csrf=synthetic",
            "x-csrf-token": "synthetic",
        }
        app = create_app(
            settings,
            db,
            StaticReadiness(),
            routers=(*PAGE_ROUTERS, file_routes.router),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:
            upload = await client.post(
                f"/api/v1/sources/{source_id}/files",
                headers=hdr,
                files={
                    "file": ("assets.csv", b"code,name\none,One\ntwo,Two\n", "text/csv"),
                    "options": (None, json.dumps({"delimiter": ","})),
                },
            )
            assert upload.status_code == 202, upload.text
            await file_job()
            land = await client.post(
                f"/api/v1/file-versions/{upload.json()['file_version_id']}/land",
                headers=hdr,
                json={"sheets": [{"name": "CSV", "table_name": "assets"}]},
            )
            assert land.status_code == 202, land.text
            await file_job()

        async with db.in_tenant(tenant) as tx:
            dataset = await tx.fetchrow(
                "SELECT id,physical::text FROM df.datasets WHERE name='assets'"
            )
            assert dataset is not None
            parquet = root / json.loads(dataset["physical"])["path"]
        assert parquet.is_file() and parquet.stat().st_mode & 0o222 == 0

        s = Setup()
        s.tenant, s.user = str(tenant), str(owner.user_id)
        s.install, s.account = (
            str(installation["installation_id"]),
            str(installation["service_account_id"]),
        )
        await seed_current_pair(db, s)
        writes: list[tuple[str, ...]] = []
        mutate_after_write = False
        remote_count = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal remote_count
            remote_count += 1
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
            assert request.headers.get("Authorization", "").startswith("Bearer ")
            codes = tuple(item["data"]["code"] for item in json.loads(request.content)["items"])
            writes.append(codes)
            if mutate_after_write:
                parquet.chmod(0o600)  # owned synthetic snapshot loses immutability
            return httpx.Response(
                200,
                json={
                    "summary": {"created": len(codes), "updated": 0, "unchanged": 0, "failed": 0},
                    "results": [
                        {
                            "index": i,
                            "status": "created",
                            "id": str(uuid5(NAMESPACE_OID, code)),
                            "version": 1,
                        }
                        for i, code in enumerate(codes)
                    ],
                },
            )

        remote = ZensClient("https://zens.test", transport=httpx.MockTransport(respond))
        bridge = BridgeRuntime(db, settings, FastAPI(), paired_fixture(s, s.client))
        bridge._tenants[tenant] = _TenantClient(
            Installation(
                installation["installation_id"],
                installation["service_account_id"],
                scopes=("ontology.read", "records.write"),
            ),
            remote,
            ServiceTokenCache(
                remote,
                s.verify,
                (s.client_id, "synthetic"),
                tenant_id=s.tenant,
                installation_id=s.install,
                account_id=s.account,
                now=lambda: s.now.timestamp(),
            ),
        )

        class ChangedReader(FileSourceReader):
            async def read_for_job(
                self, mapping: ValidatedMapping, principal: PolicyPrincipal, ctx: JobContext
            ) -> SourceRead:
                result = await super().read_for_job(mapping, principal, ctx)
                async with ctx.tenant() as tx:
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                return result

        async def exercise(
            key: str,
            reader: FileSourceReader,
            status: str,
            count: int,
            error: str = "",
            *,
            batch_size: int = 500,
        ) -> None:
            spec = replace(
                SPEC,
                id=uuid4(),
                key=key,
                tenant_id=tenant,
                owner_id=owner.user_id,
                source_dataset_id=dataset["id"],
                batch_size=batch_size,
            )
            admission = FileAdmissionReader(root) if key == "complete" else None
            coordinator = MasterSyncCoordinator(
                db, target_factory(bridge.master_target), reader, admission=admission
            )
            await coordinator.save(spec, owner.user_id, {"type": "manual"})
            if admission is not None:
                # Actual registered landed source and PG metadata bounds;
                # the owner cannot queue known oversized input or mutable files.
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.datasets SET row_estimate=10001 WHERE id=$1", dataset["id"]
                    )
                with pytest.raises(MappingError, match="source_too_large"):
                    await coordinator.enqueue_run(tenant, owner.user_id, spec.id)
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.datasets SET row_estimate=2 WHERE id=$1", dataset["id"]
                    )
                parquet.chmod(0o600)
                with pytest.raises(MappingError, match="source_snapshot_changed"):
                    await coordinator.enqueue_run(tenant, owner.user_id, spec.id)
                parquet.chmod(0o444)
            registry = Registry()
            coordinator.register(registry)
            worker = Executor(
                db,
                registry,
                SYSTEM_CLOCK,
                worker_id="master-file:1",
                role="worker",
                concurrency=1,
                tenant_limit=2,
            )
            created = await coordinator.enqueue_run(tenant, owner.user_id, spec.id)
            before = len(writes)
            await worker.run_until_idle()
            assert len(writes) - before == count
            async with db.in_tenant(tenant) as tx:
                row = await tx.fetchrow(
                    "SELECT status,error_code FROM df.master_sync_runs WHERE id=$1", created.run_id
                )
                assert row and dict(row) == {"status": status, "error_code": error}, row
                audit = await tx.fetchval(
                    "SELECT count(*) FROM df.audit_log "
                    "WHERE action='master_sync.source_read' AND target_id=$1",
                    str(spec.id),
                )
                assert audit == (1 if status == "succeeded" or key in {"changed", "mutated"} else 0)
            assert not (root / "tmp" / "worker" / str(tenant) / str(created.job_id)).exists()

        try:
            # StaticReadiness bypasses startup. The actual target must fail
            # closed before seeing any OAuth request or remote mutation until
            # the genuine startup helper initializes this synthetic canary.
            async with db.platform() as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.platform_secrets WHERE name=$1", CANARY_NAME
                    )
                    == 0
                )
            with pytest.raises(BridgeError, match="permission_denied") as denied:
                await bridge.master_target(tenant)
            assert denied.value.status == 403 and remote_count == 0 and not writes
            await initialize_source_epoch(db, settings.master_key)
            async with db.platform() as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.platform_secrets WHERE name=$1", CANARY_NAME
                    )
                    == 1
                )
            assert remote_count == 0 and not writes

            await exercise("complete", FileSourceReader(db, worker_settings), "succeeded", 1)
            assert set(writes[0]) == {"one", "two"}
            await exercise(
                "rowlimit",
                FileSourceReader(db, worker_settings, limits=Limits(max_rows=1)),
                "failed",
                0,
                "source_too_large",
            )
            await exercise(
                "bytelimit",
                FileSourceReader(db, worker_settings, limits=Limits(max_bytes=1)),
                "failed",
                0,
                "source_too_large",
            )
            await exercise(
                "aggregate",
                FileSourceReader(db, worker_settings, limits=Limits(max_bytes=300)),
                "failed",
                0,
                "source_too_large",
            )
            await exercise(
                "changed", ChangedReader(db, worker_settings), "failed", 0, "mapping_changed"
            )
            mutate_after_write = True
            await exercise(
                "mutated",
                FileSourceReader(db, worker_settings),
                "failed",
                1,
                "source_snapshot_changed",
                batch_size=1,
            )
        finally:
            await bridge.aclose()

    run(with_db(migrated_db, body))
