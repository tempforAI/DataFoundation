"""Actual PG cron schedule slot/queue/controller component; upstream is a test Target."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import UUID, uuid4

import duckdb
import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect.master_sync.admission import FileAdmissionReader
from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator
from datafoundation.connect.master_sync.cron import TICK_KIND
from datafoundation.connect.master_sync.file_reader import FileSourceReader
from datafoundation.connect.master_sync.mapping import MappingError
from datafoundation.connect.master_sync.runtime import master_available, master_cron_available
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.jobs.errors import LeaseLost
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.queue import Job, cancel, claim, enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database, Row
from tests.live.connect.master_sync.test_coordinator import Target
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_cron_actual_slot_lifecycle(migrated_db: MetaDb, tmp_path: Path) -> None:
    root = tmp_path.resolve()
    for part in ("files", "tmp/worker", "extensions"):
        (root / part).mkdir(parents=True)
    loaded = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        foreign = await new_tenant(db)
        outsider = await new_member(db, foreign, identity="owner")
        sid, dset, version = uuid4(), uuid4(), uuid4()
        path = root / "files" / str(tenant) / str(sid) / str(version) / "assets.parquet"
        path.parent.mkdir(parents=True)
        (root / "tmp/worker" / str(tenant)).mkdir()
        # Actual immutable native Parquet fixture. No external source/network.
        conn = duckdb.connect()
        try:
            conn.execute(
                "CREATE TABLE asset AS SELECT * FROM (VALUES ('a','A'),('b','B')) AS t(code,name)"
            )
            conn.table("asset").write_parquet(str(path))
        finally:
            conn.close()
        path.chmod(0o400)
        for tid in (tenant, foreign):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                   VALUES($1,$2,'synthetic_file','Synthetic file','file',1,$3)""",
                sid,
                tenant,
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.file_versions(id,tenant_id,source_id,file_name,size_bytes,sha256,
                   format,status,original_path,uploaded_by)
                   VALUES($1,$2,$3,'assets.csv',32,$4,'csv','ready',$5,$6)""",
                version,
                tenant,
                sid,
                "0" * 64,
                f"incoming/{tenant}/{version}.csv",
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,physical,
                   owner_id,row_estimate,last_loaded_at)
                   VALUES($1,$2,'raw','assets','lake','file_snapshot','upload',$3::jsonb,$4,2,
                          clock_timestamp())""",
                dset,
                tenant,
                json.dumps({"file_version_id": str(version), "path": str(path.relative_to(root))}),
                owner.user_id,
            )
            for i, key in enumerate(("code", "name"), 1):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                       logical_type,engine_type,sensitivity)
                       VALUES($1,$2,$3,$4,$5,'string','VARCHAR','public')""",
                    uuid4(),
                    tenant,
                    dset,
                    i,
                    key,
                )
        manual_marker = "test:1:export-audit-01234567:master-file-v1"
        cron_marker = "test:2:export-audit-01234567:master-file-v1:master-cron-v1"

        async def heartbeat(id_: str) -> None:
            async with db.platform() as tx:
                await tx.execute(
                    """INSERT INTO df.df_worker_heartbeats(worker_id,host,role,version,
                       started_at,beat_at)
                       VALUES($1,'test','worker','synthetic',clock_timestamp(),clock_timestamp())""",
                    id_,
                )

        await heartbeat(manual_marker)
        assert await master_available(db, settings)
        assert not await master_cron_available(db, settings)

        target = Target()

        async def factory(tid: UUID) -> Target:
            assert tid == tenant
            return target

        admit = FileAdmissionReader(root)
        coordinator = MasterSyncCoordinator(db, factory, admit, admission=admit)
        worker = MasterSyncCoordinator(
            db,
            factory,
            FileSourceReader(db, WorkerSnapshotSettings(root, root / "extensions", 256, 1, 1024)),
            admission=admit,
        )
        registry = Registry()
        worker.register(registry, cron_enabled=True)
        from datetime import timedelta

        registry.register(TICK_KIND, worker.cron_ticks.handle, timeout=timedelta(seconds=30))
        executor = Executor(
            db,
            registry,
            SYSTEM_CLOCK,
            worker_id=cron_marker,
            role="worker",
            concurrency=1,
            tenant_limit=2,
        )
        app = create_app(settings, db, StaticReadiness())
        app.state.master_sync_coordinator = coordinator

        async def file_ready() -> bool:
            return await master_available(db, settings)

        async def cron_ready() -> bool:
            return await master_cron_available(db, settings)

        app.state.master_sync_available = file_ready
        app.state.master_sync_cron_available = cron_ready
        hdr = {
            "cookie": f"__Host-df_session={owner.token}; __Host-df_csrf=synthetic",
            "x-csrf-token": "synthetic",
        }
        outsider_hdr = {
            "cookie": f"__Host-df_session={outsider.token}; __Host-df_csrf=synthetic",
            "x-csrf-token": "synthetic",
        }
        fmt = {
            "key": "assets_cron",
            "name": "Assets cron",
            "source_dataset_id": str(dset),
            "object_type": "item",
            "identity": {"mode": "identity", "parts": [{"property": "code", "column": "code"}]},
            "fields": [{"property": "name", "column": "name"}],
            "schedule": {"type": "cron", "cron": "* * * * *"},
            "enabled": True,
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.example.test"
        ) as api:
            capabilities = await api.get("/api/v1/master-syncs/capabilities", headers=hdr)
            assert capabilities.status_code == 200
            assert capabilities.json()["manual"] is True and capabilities.json()["cron"] is False
            assert capabilities.json()["min_interval_seconds"] == coordinator.min_interval
            assert (
                await api.post("/api/v1/master-syncs", headers=hdr, json=fmt)
            ).status_code == 409
            await heartbeat(cron_marker)
            assert await master_cron_available(db, settings)
            capabilities = await api.get("/api/v1/master-syncs/capabilities", headers=hdr)
            assert capabilities.json()["manual"] is True and capabilities.json()["cron"] is True
            created = await api.post("/api/v1/master-syncs", headers=hdr, json=fmt)
            assert created.status_code == 201, created.text
            data = created.json()
            mid = UUID(data["id"])
            url = f"/api/v1/master-syncs/{mid}"
            assert data["schedule"]["timezone"] == "Asia/Shanghai"
            assert (await api.get(url, headers=outsider_hdr)).status_code == 404

            async def slot() -> Row:
                async with db.in_tenant(tenant) as tx:
                    row = await tx.fetchrow(
                        "SELECT * FROM df.master_sync_schedules WHERE master_sync_id=$1", mid
                    )
                    assert row is not None
                    return row

            async def due() -> Row:
                # Simulate outage over three minute boundaries in synthetic DB.
                async with db.in_tenant(tenant) as tx:
                    row = await tx.fetchrow(
                        """UPDATE df.master_sync_schedules
                           SET next_fire_at=clock_timestamp()-interval '3 min'
                           WHERE master_sync_id=$1 RETURNING *""",
                        mid,
                    )
                    assert row is not None
                    await tx.execute(
                        "UPDATE df.df_jobs SET run_at=$2 WHERE id=$1",
                        row["tick_job_id"],
                        row["next_fire_at"],
                    )
                    return row

            async def take(kind: str) -> Job:
                job = await claim(db, (kind,), 2, cron_marker)
                assert job is not None
                return job

            async def state() -> tuple[int, int]:
                async with db.in_tenant(tenant) as tx:
                    n = await tx.fetchval(
                        "SELECT count(*) FROM df.master_sync_runs WHERE master_sync_id=$1", mid
                    )
                    active = await tx.fetchval(
                        """SELECT count(*) FROM df.master_sync_runs
                        WHERE master_sync_id=$1 AND status IN ('queued','running')""",
                        mid,
                    )
                    return int(n), int(active)

            first = await slot()
            async with db.in_tenant(tenant) as tx:
                assert first["next_fire_at"] > await tx.fetchval("SELECT clock_timestamp()")
            assert await state() == (0, 0)
            async with db.in_tenant(foreign) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.master_sync_schedules WHERE master_sync_id=$1", mid
                    )
                    == 0
                )
            await due()
            # Old/manual worker is actually unable to claim separate tick kind.
            assert await claim(db, ("master_sync",), 2, manual_marker) is None
            manual = await api.post(url + "/run", headers=hdr, json={"full": False})
            assert manual.status_code == 202
            manual_job = await take("master_sync")
            tick = await take(TICK_KIND)
            await executor._execute(tick)
            deferred = await slot()
            assert deferred["due_occurrence"] == first["tick_occurrence"]
            assert deferred["tick_job_id"] != first["tick_job_id"]
            assert await state() == (1, 1) and not target.calls
            # Same old lease/payload cannot consume a second occurrence.
            with pytest.raises(LeaseLost):
                await worker.cron_ticks.handle(JobContext(db, tick, SYSTEM_CLOCK))
            await executor._execute(manual_job)
            assert await state() == (2, 1)
            assert (await slot())["due_occurrence"] is None
            schedule_job = await take("master_sync")
            await executor._execute(schedule_job)
            assert await state() == (2, 0)
            assert target.remote == {"a", "b"}  # fixture target only; no actual Go claim
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        """SELECT count(*) FROM df.df_jobs
                    WHERE target_id=$1 AND kind='master_sync_schedule' AND status='pending'""",
                        mid,
                    )
                    == 1
                )
                assert (
                    await tx.fetchval(
                        """SELECT count(*) FROM df.master_sync_runs
                    WHERE master_sync_id=$1 AND status='succeeded'""",
                        mid,
                    )
                    == 2
                )

            # Force a conflicting future pending slot in synthetic meta only.
            # Actual run insertion and next slot must roll back together.
            await due()
            rollover = await take(TICK_KIND)
            before = await slot()
            async with db.in_tenant(tenant) as tx:
                competitor = await enqueue(
                    tx,
                    tenant_id=tenant,
                    kind=TICK_KIND,
                    target_id=mid,
                    idempotency_key=f"synthetic-conflict:{uuid4()}",
                    dedupe_key=f"master_schedule:{tenant}:{mid}",
                    payload={"generation": str(uuid4()), "occurrence": str(uuid4())},
                )
                assert competitor is not None
            with pytest.raises(MappingError, match="master_sync_running"):
                await worker.cron_ticks.handle(JobContext(db, rollover, SYSTEM_CLOCK))
            assert await state() == (2, 0)
            assert (await slot())["tick_job_id"] == before["tick_job_id"]
            async with db.in_tenant(tenant) as tx:
                assert await cancel(tx, competitor)
            await executor._execute(rollover)
            assert await state() == (3, 1)
            await executor._execute(await take("master_sync"))
            assert await state() == (3, 0)

            # Real held tick row versus mapping save: no inverse-lock wait,
            # whole edit rolls back and returns 409, not a partial new generation.
            locked_slot = await slot()
            stamp = (await api.get(url, headers=hdr)).json()["updated_at"]
            blocked_edit = {k: v for k, v in fmt.items() if k != "key"}
            blocked_edit["schedule"] = {"type": "cron", "cron": "*/3 * * * *", "timezone": "UTC"}
            blocked_edit["if_updated_at"] = stamp
            async with db.in_tenant(tenant) as locker:
                assert (
                    await locker.fetchval(
                        "SELECT id FROM df.df_jobs WHERE id=$1 FOR UPDATE",
                        locked_slot["tick_job_id"],
                    )
                    == locked_slot["tick_job_id"]
                )
                blocked = await asyncio.wait_for(
                    api.put(url, headers=hdr, json=blocked_edit), timeout=3
                )
                assert blocked.status_code == 409, blocked.text
            assert (await slot())["generation"] == locked_slot["generation"]
            assert (await api.get(url, headers=hdr)).json()["updated_at"] == stamp

            # Stale claimed occurrence invalidated by current CAS edit, cannot rebind.
            await due()
            old_tick = await take(TICK_KIND)
            old_slot = await slot()
            current = (await api.get(url, headers=hdr)).json()
            edit = {k: v for k, v in fmt.items() if k != "key"}
            edit["schedule"] = {"type": "cron", "cron": "*/2 * * * *", "timezone": "Asia/Shanghai"}
            edit["if_updated_at"] = current["updated_at"]
            changed = await api.put(url, headers=hdr, json=edit)
            assert changed.status_code == 200, changed.text
            new_slot = await slot()
            assert new_slot["generation"] != old_slot["generation"]
            await executor._execute(old_tick)
            assert await state() == (3, 0)
            stale = await api.put(url, headers=hdr, json=edit)
            assert stale.status_code == 409 and stale.json()["error"]["code"] == "version_conflict"

            # Disabling cancels real but not-yet-claimed manual task and future tick.
            pending = await api.post(url + "/run", headers=hdr, json={})
            assert pending.status_code == 202
            latest = changed.json()
            async with db.platform() as tx:
                await tx.execute(
                    "DELETE FROM df.df_worker_heartbeats WHERE worker_id=ANY($1::text[])",
                    [cron_marker, manual_marker],
                )
            assert not await master_cron_available(db, settings)
            assert not await master_available(db, settings)
            unavailable = await api.get("/api/v1/master-syncs/capabilities", headers=hdr)
            assert unavailable.status_code == 200
            assert unavailable.json()["manual"] is False and unavailable.json()["cron"] is False
            edit["if_updated_at"] = latest["updated_at"]
            edit["enabled"] = False
            changed_while_down = await api.put(
                url, headers=hdr, json={**edit, "name": "Changed while down"}
            )
            assert changed_while_down.status_code == 409
            assert (await api.get(url, headers=hdr)).json()["updated_at"] == latest["updated_at"]
            stopped = await api.put(url, headers=hdr, json=edit)
            assert stopped.status_code == 200, stopped.text
            assert not stopped.json()["enabled"]
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.master_sync_schedules WHERE master_sync_id=$1", mid
                    )
                    == 0
                )
                assert (
                    await tx.fetchval(
                        "SELECT status FROM df.df_jobs WHERE id=$1", UUID(pending.json()["job_id"])
                    )
                    == "canceled"
                )
                assert (
                    await tx.fetchval(
                        "SELECT status FROM df.master_sync_runs WHERE id=$1",
                        UUID(pending.json()["run_id"]),
                    )
                    == "canceled"
                )

            # Reenable schedules from now, repair cancellation without reused job key.
            await heartbeat(cron_marker)
            edit["if_updated_at"] = stopped.json()["updated_at"]
            edit["enabled"] = True
            enabled = await api.put(url, headers=hdr, json=edit)
            assert enabled.status_code == 200
            old = await slot()
            async with db.in_tenant(tenant) as tx:
                assert old["next_fire_at"] > await tx.fetchval("SELECT clock_timestamp()")
                assert await cancel(tx, old["tick_job_id"])

            async def repair() -> bool:
                async with db.in_tenant(tenant) as tx:
                    return await worker.cron_ticks.repair(tx, tenant, mid)

            assert sorted(await asyncio.gather(repair(), repair())) == [False, True]
            repaired = await slot()
            assert (
                repaired["tick_occurrence"] == old["tick_occurrence"]
                and repaired["tick_job_id"] != old["tick_job_id"]
            )

            # Reclaim expired real lease. Original attempt cannot materialize.
            await due()
            expired = await take(TICK_KIND)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.df_jobs SET locked_until=clock_timestamp()-interval '1 sec' "
                    "WHERE id=$1",
                    expired.id,
                )
            with pytest.raises(LeaseLost):
                await worker.cron_ticks.handle(JobContext(db, expired, SYSTEM_CLOCK))
            reclaim = await take(TICK_KIND)
            assert reclaim.id == expired.id and reclaim.attempts == expired.attempts + 1
            await executor._execute(reclaim)
            assert await state() == (5, 1)
            await executor._execute(await take("master_sync"))
            assert await state() == (5, 0)

            # Any current source/owner permission loss before tick => zero new run.
            await due()
            async with db.in_tenant(tenant) as tx:
                await tx.execute("UPDATE df.datasets SET row_estimate=10001 WHERE id=$1", dset)
            await executor._execute(await take(TICK_KIND))
            assert await state() == (5, 0)
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval("SELECT state FROM df.master_syncs WHERE id=$1", mid)
                    == "invalid"
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.master_sync_schedules WHERE master_sync_id=$1", mid
                    )
                    == 0
                )

            # Existing 60-second definition was valid when the server accepted
            # it. A freshly configured worker now has a stricter 120s minimum.
            # Both actual claim and hourly repair must block without new runs.
            async with db.in_tenant(tenant) as tx:
                await tx.execute("UPDATE df.datasets SET row_estimate=2 WHERE id=$1", dset)
            corrected = (await api.get(url, headers=hdr)).json()
            edit["if_updated_at"] = corrected["updated_at"]
            edit["schedule"] = {
                "type": "cron",
                "cron": "* * * * *",
                "timezone": "Asia/Shanghai",
            }
            assert (await api.put(url, headers=hdr, json=edit)).status_code == 200
            strict_worker = MasterSyncCoordinator(
                db,
                factory,
                FileSourceReader(
                    db, WorkerSnapshotSettings(root, root / "extensions", 256, 1, 1024)
                ),
                admission=admit,
                min_interval=120,
            )
            strict_registry = Registry()
            strict_worker.register(strict_registry, cron_enabled=True)
            strict_registry.register(
                TICK_KIND, strict_worker.cron_ticks.handle, timeout=timedelta(seconds=30)
            )
            strict_executor = Executor(
                db,
                strict_registry,
                SYSTEM_CLOCK,
                worker_id=cron_marker,
                role="worker",
                concurrency=1,
                tenant_limit=2,
            )
            await due()
            write_count = list(target.calls)
            await strict_executor._execute(await take(TICK_KIND))
            assert await state() == (5, 0) and target.calls == write_count
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval("SELECT state FROM df.master_syncs WHERE id=$1", mid)
                    == "invalid"
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.master_sync_schedules WHERE master_sync_id=$1", mid
                    )
                    == 0
                )
            corrected = (await api.get(url, headers=hdr)).json()
            edit["if_updated_at"] = corrected["updated_at"]
            assert (await api.put(url, headers=hdr, json=edit)).status_code == 200
            old_short = await slot()
            async with db.in_tenant(tenant) as tx:
                assert not await strict_worker.cron_ticks.repair(tx, tenant, mid)
                assert (
                    await tx.fetchval(
                        "SELECT status FROM df.df_jobs WHERE id=$1", old_short["tick_job_id"]
                    )
                    == "canceled"
                )
                assert (
                    await tx.fetchval("SELECT state FROM df.master_syncs WHERE id=$1", mid)
                    == "invalid"
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.master_sync_schedules WHERE master_sync_id=$1", mid
                    )
                    == 0
                )
            assert await state() == (5, 0) and target.calls == write_count

            # Explicit current reenable after correcting source; owner revocation
            # before claim is an independent real current-authorization negative.
            async with db.in_tenant(tenant) as tx:
                await tx.execute("UPDATE df.datasets SET row_estimate=2 WHERE id=$1", dset)
            corrected = (await api.get(url, headers=hdr)).json()
            edit["if_updated_at"] = corrected["updated_at"]
            assert (await api.put(url, headers=hdr, json=edit)).status_code == 200
            await due()
            writes_before = list(target.calls)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.org_members SET status='disabled' WHERE id=$1", owner.user_id
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            await executor._execute(await take(TICK_KIND))
            assert await state() == (5, 0) and target.calls == writes_before
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval("SELECT state FROM df.master_syncs WHERE id=$1", mid)
                    == "invalid"
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.master_sync_schedules WHERE master_sync_id=$1", mid
                    )
                    == 0
                )

    run(with_db(migrated_db, body))


def test_cron_forward_no_legacy_activation(ns_empty_db: MetaDb) -> None:
    from datafoundation.store import CheckViolation, migrate
    from tests.support.metadb_fixtures import APP_VERSION

    files = [m for m in migrate.load_migrations() if m.version <= "0017_master_sync_schedule"]
    assert files[-2].version == "0016_agent_result_watermarks"
    assert files[-1].version == "0017_master_sync_schedule"
    run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, files[:-1]))

    async def seed(db: Database) -> tuple[UUID, UUID, UUID]:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        dataset, mapping = uuid4(), uuid4()
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                   VALUES($1,$2,'raw','legacy_cron','lake','ducklake','upload',$3)""",
                dataset,
                tenant,
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.master_syncs(id,tenant_id,key,name,source_dataset_id,object_type,
                   identity,fields,schedule,enabled,owner_id)
                   VALUES($1,$2,'old_cron','Old cron',$3,'item',
                   '{"mode":"identity","parts":[]}'::jsonb,'[]'::jsonb,
                   '{"type":"cron","cron":"* * * * *","timezone":"UTC"}'::jsonb,true,$4)""",
                mapping,
                tenant,
                dataset,
                owner.user_id,
            )
            old_job = await enqueue(
                tx,
                tenant_id=tenant,
                kind="master_sync",
                target_id=mapping,
                idempotency_key=f"legacy:{mapping}",
                payload={"run_id": str(uuid4())},
            )
            assert old_job is not None
        with pytest.raises(CheckViolation):
            async with db.in_tenant(tenant) as tx:
                await enqueue(
                    tx,
                    tenant_id=tenant,
                    kind=TICK_KIND,
                    target_id=mapping,
                    idempotency_key=f"legacy_tick:{mapping}",
                    payload={},
                )
        return tenant, mapping, old_job

    tenant, mapping, old_job = run(with_db(ns_empty_db, seed))
    report = run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, files))
    assert report.applied == ("0017_master_sync_schedule",)

    async def verify(db: Database) -> None:
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval("SELECT enabled FROM df.master_syncs WHERE id=$1", mapping)
                is True
            )
            assert await tx.fetchval("SELECT count(*) FROM df.master_sync_schedules") == 0
            assert (
                await tx.fetchval("SELECT status FROM df.df_jobs WHERE id=$1", old_job) == "pending"
            )
            new_job = await enqueue(
                tx,
                tenant_id=tenant,
                kind=TICK_KIND,
                target_id=mapping,
                idempotency_key=f"new_tick:{mapping}",
                payload={},
            )
            assert new_job is not None

    run(with_db(ns_empty_db, verify))
