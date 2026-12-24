from collections.abc import Mapping
from dataclasses import replace
from uuid import NAMESPACE_OID, UUID, uuid4, uuid5

import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator, SourceRead
from datafoundation.connect.master_sync.mapping import MappingError, ValidatedMapping
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.registry import Registry
from datafoundation.policy.decision import DatasetSpec, PolicyPrincipal
from datafoundation.store import Database
from tests.connect.master_sync.test_master_sync import DOC, SPEC, D, T, U
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


class Source:
    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = [
            {"code": f"asset-{i}", "name": f"Name-{i}"} for i in range(2345)
        ]
        self.complete = True
        self.reads = 0

    async def verify_filter(self, ds: DatasetSpec, expression: str) -> frozenset[str]:
        assert ds.id == D and expression == "name IS NOT NULL"
        return frozenset({"name"})

    async def read(self, mapping: ValidatedMapping, owner: PolicyPrincipal) -> SourceRead:
        assert mapping.spec.tenant_id == T and owner.user_id == U
        self.reads += 1
        return SourceRead(T, D, list(self.rows), "UTC", self.complete)


class Target:
    def __init__(self) -> None:
        self.remote: set[str] = set()
        self.calls: list[int] = []
        self.crashed = False
        self.fail_permission = False

    async def ontology(self) -> Mapping[str, object]:
        return {"seq": 1, "doc": DOC}

    async def upsert(
        self, object_key: str, match: str, records: tuple[Mapping[str, object], ...]
    ) -> Mapping[str, object]:
        assert object_key == "item" and match == "$identity"
        if len(self.calls) == 3 and not self.crashed:
            self.crashed = True
            raise RuntimeError("synthetic crash before fourth batch")
        self.calls.append(len(records))
        result = []
        summary = {"created": 0, "updated": 0, "unchanged": 0, "failed": 0}
        for i, record in enumerate(records):
            code = str(record["code"])
            if self.fail_permission:
                summary["failed"] += 1
                result.append(
                    {"index": i, "status": "failed", "error": {"code": "permission_denied"}}
                )
            else:
                status = "unchanged" if code in self.remote else "created"
                self.remote.add(code)
                summary[status] += 1
                result.append(
                    {
                        "index": i,
                        "status": status,
                        "id": str(uuid5(NAMESPACE_OID, code)),
                        "version": 1,
                    }
                )
        return {"summary": summary, "results": result}


async def seed(db: Database) -> None:
    async with db.in_tenant(T) as tx:
        await tx.execute(
            "INSERT INTO df.tenants(id,org_authz_version,org_synced_at)"
            " VALUES($1,1,clock_timestamp())",
            T,
        )
        await tx.execute(
            """INSERT INTO df.org_snapshots(tenant_id,authz_version,timezone,generated_at)
               VALUES($1,1,'UTC',clock_timestamp())""",
            T,
        )
        await tx.execute(
            """INSERT INTO df.org_members(tenant_id,id,name,status,identity)
               VALUES($1,$2,'Owner','active','owner')""",
            T,
            U,
        )
        await tx.execute(
            """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
               VALUES($1,$2,'raw','assets','lake','ducklake','upload',$3)""",
            D,
            T,
            U,
        )
        for i, name in enumerate(("code", "name"), 1):
            await tx.execute(
                """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                   logical_type,engine_type,sensitivity)
                   VALUES($1,$2,$3,$4,$5,'string','VARCHAR','public')""",
                uuid4(),
                T,
                D,
                i,
                name,
            )


def test_queue_real_retry_owner_auth_and_complete_source(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        await seed(db)
        source, target = Source(), Target()

        async def targets(tenant: UUID) -> Target:
            assert tenant == T
            return target

        coordinator = MasterSyncCoordinator(db, targets, source)
        mapping = replace(SPEC, filter_sql="name IS NOT NULL")
        await coordinator.save(mapping, U, {"type": "manual"})
        registry = Registry()
        coordinator.register(registry)
        worker = Executor(
            db,
            registry,
            SYSTEM_CLOCK,
            worker_id="test-master:1",
            role="worker",
            concurrency=1,
            tenant_limit=2,
            claim_interval=0.01,
        )
        made = await coordinator.enqueue_run(T, U, SPEC.id)
        with pytest.raises(MappingError, match="master_sync_running"):
            await coordinator.enqueue_run(T, U, SPEC.id)
        await worker.run_until_idle()
        assert len(target.remote) == 1500 and target.calls == [500, 500, 500]
        async with db.in_tenant(T) as tx:
            status = await tx.fetchrow("SELECT status,checkpoint,sent FROM df.master_sync_runs")
            assert status and status["status"] == "running" and status["sent"] == 1500
            assert status["checkpoint"] is not None
            # Advance the synthetic pending job's schedule; no production clock or data modified.
            await tx.execute(
                "UPDATE df.df_jobs SET run_at=clock_timestamp() WHERE id=$1", made.job_id
            )
        await worker.run_until_idle()
        assert len(target.remote) == 2345 and target.calls == [500, 500, 500, 500, 345]
        async with db.in_tenant(T) as tx:
            status = await tx.fetchrow(
                "SELECT status,sent,created FROM df.master_sync_runs WHERE id=$1", made.run_id
            )
            assert status and dict(status) == {"status": "succeeded", "sent": 2345, "created": 2345}
            assert await tx.fetchval("SELECT count(*) FROM df.master_sync_state") == 2345
            assert (
                await tx.fetchval("SELECT status FROM df.df_jobs WHERE id=$1", made.job_id)
                == "done"
            )

        next_run = await coordinator.enqueue_run(T, U, SPEC.id)
        await worker.run_until_idle()
        async with db.in_tenant(T) as tx:
            assert (
                await tx.fetchval(
                    "SELECT unchanged_skipped FROM df.master_sync_runs WHERE id=$1", next_run.run_id
                )
                == 2345
            )
        assert len(target.calls) == 5
        # An incomplete source cannot result in any new upserts or missing-state changes.
        source.complete = False
        incomplete = await coordinator.enqueue_run(T, U, SPEC.id, full=True)
        await worker.run_until_idle()
        async with db.in_tenant(T) as tx:
            assert (
                await tx.fetchval(
                    "SELECT status FROM df.master_sync_runs WHERE id=$1", incomplete.run_id
                )
                == "failed"
            )
        assert len(target.calls) == 5
        source.complete = True
        revoked = await coordinator.enqueue_run(T, U, SPEC.id, full=True)
        async with db.in_tenant(T) as tx:
            await tx.execute("UPDATE df.org_members SET identity='member' WHERE id=$1", U)
        await worker.run_until_idle()
        assert len(target.calls) == 5
        async with db.in_tenant(T) as tx:
            assert (
                await tx.fetchval(
                    "SELECT status FROM df.master_sync_runs WHERE id=$1", revoked.run_id
                )
                == "failed"
            )

    run(with_db(migrated_db, body))


def test_revocation_between_remote_batches_stops_next_write(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        await seed(db)
        source = Source()

        class RevokingTarget(Target):
            async def upsert(
                self, key: str, match: str, records: tuple[Mapping[str, object], ...]
            ) -> Mapping[str, object]:
                result = await super().upsert(key, match, records)
                async with db.in_tenant(T) as tx:
                    await tx.execute("UPDATE df.org_members SET status='disabled' WHERE id=$1", U)
                return result

        target = RevokingTarget()

        async def targets(tenant: UUID) -> Target:
            assert tenant == T
            return target

        coordinator = MasterSyncCoordinator(db, targets, source)
        await coordinator.save(SPEC, U, {"type": "manual"})
        registry = Registry()
        coordinator.register(registry)
        worker = Executor(
            db,
            registry,
            SYSTEM_CLOCK,
            worker_id="test-master:2",
            role="worker",
            concurrency=1,
            tenant_limit=2,
            claim_interval=0.01,
        )
        made = await coordinator.enqueue_run(T, U, SPEC.id)
        await worker.run_until_idle()
        assert target.calls == [500] and len(target.remote) == 500
        async with db.in_tenant(T) as tx:
            row = await tx.fetchrow(
                "SELECT status,sent,error_code FROM df.master_sync_runs WHERE id=$1", made.run_id
            )
            assert row and dict(row) == {
                "status": "failed",
                "sent": 500,
                "error_code": "permission_denied",
            }
            assert await tx.fetchval("SELECT count(*) FROM df.master_sync_state") == 500

    run(with_db(migrated_db, body))
