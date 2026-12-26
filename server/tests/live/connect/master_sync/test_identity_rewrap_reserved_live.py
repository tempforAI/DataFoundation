"""Source-only fixture: no registry or production dispatch of the reserved helper."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.connect.master_sync import rewrap_reserved as reserved
from datafoundation.connect.master_sync.execution import ItemOutcome
from datafoundation.connect.master_sync.mapping import DeletePolicy
from datafoundation.connect.master_sync.planner import build_plan
from datafoundation.connect.master_sync.repository import (
    LeaseProof,
    commit_batch,
    prepare_run,
    read_missing_identity_material,
)
from datafoundation.connect.master_sync.rewrap_reserved import (
    ReservedIdentity,
    rewrap_identity_reserved,
)
from datafoundation.jobs.queue import claim, enqueue, finish
from datafoundation.store import Database, Row, Tx
from datafoundation.store.key_epoch import EpochKeyring
from datafoundation.store.tenant_secret_rewrap_reserved import (
    ReservedLease,
    RewrapRefused,
    _same_epoch,
)
from tests.connect.master_sync.test_master_sync import CTX, VM
from tests.live.connect.master_sync.test_repository import seed
from tests.live.connect.test_source_epoch_live import _prepared
from tests.live.store.test_key_epoch_db_live import _transition
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


async def _rows(db: Database, item: ReservedIdentity) -> tuple[Row, Row, Row]:
    async with db.in_tenant(item.tenant) as tx:
        state = await tx.fetchrow(
            "SELECT * FROM df.master_sync_state WHERE master_sync_id=$1 AND identity_digest=$2",
            item.mapping_id,
            item.digest,
        )
        assert state is not None
        mapping = await tx.fetchrow("SELECT * FROM df.master_syncs WHERE id=$1", item.mapping_id)
        origin = await tx.fetchrow(
            "SELECT * FROM df.master_sync_runs WHERE id=$1", state["identity_material_run_id"]
        )
        assert mapping is not None and origin is not None
        return state, mapping, origin


def _same(before: Row, after: Row, excluded: frozenset[str] = frozenset()) -> None:
    if set(before.keys()) != set(after.keys()) or any(
        before[k] != after[k] for k in before.keys() if k not in excluded
    ):
        raise AssertionError("reserved rewrap changed immutable snapshot")


def test_identity_rewrap_actual_lease_and_retained_origin(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body(db: Database) -> None:
        old, new = Secret(random_key()), Secret(random_key())
        await initialize_source_epoch(db, old)
        # Synthetic mark-retention component only: ordinary admission refuses mark.
        mapping = replace(
            VM, spec=replace(VM.spec, delete_policy=DeletePolicy("mark", "name", "x"))
        )
        spec = mapping.spec
        await seed(db, mapping)
        rid = uuid4()
        async with db.in_tenant(spec.tenant_id) as tx:
            jid = await enqueue(
                tx,
                tenant_id=spec.tenant_id,
                kind="master_sync",
                target_id=spec.id,
                idempotency_key=f"master_sync:{spec.id}:{rid}",
                dedupe_key=f"master_sync:{spec.id}",
                payload={"run_id": str(rid)},
            )
            assert jid is not None
            await tx.execute(
                """INSERT INTO df.master_sync_runs
                   (id,tenant_id,master_sync_id,trigger,status,job_id)
                   VALUES($1,$2,$3,'manual','running',$4)""",
                rid,
                spec.tenant_id,
                spec.id,
                jid,
            )
        job = await claim(db, ["master_sync"], 4, "synthetic-origin:1")
        assert job is not None and job.id == jid
        proof = LeaseProof(job.locked_by, job.attempts)
        plan = build_plan(mapping, [{"code": "local-only", "name": "N"}], CTX, {})
        digest = plan.rows[0].identity_digest
        await prepare_run(db, mapping, rid, jid, plan, lease=proof)
        await commit_batch(
            db,
            mapping,
            rid,
            jid,
            plan,
            plan.rows,
            (ItemOutcome(0, "created", uuid4(), 1),),
            digest,
            master_key=old,
            retain_identity=True,
            lease=proof,
        )
        item = ReservedIdentity(spec.tenant_id, spec.id, digest)
        async with db.in_tenant(spec.tenant_id) as tx:
            rewrap_id = await enqueue(
                tx,
                tenant_id=spec.tenant_id,
                kind="credential_rewrap",
                idempotency_key=f"rewrap:2:{spec.tenant_id}",
            )
        assert rewrap_id is not None
        worker = await claim(db, ["credential_rewrap"], 4, "synthetic-rewrap:1")
        assert worker is not None and worker.id == rewrap_id
        lease = ReservedLease(worker.id, worker.locked_by, worker.attempts)
        with pytest.raises(RewrapRefused):
            await rewrap_identity_reserved(db, new, old, item, lease)
        await _prepared(migrated_db, old, new)
        with pytest.raises(RewrapRefused):
            await rewrap_identity_reserved(db, new, old, item, lease)
        await _transition(migrated_db, "rewrapping", 2, 1, 4)
        # Incomplete old run cannot be treated as retained finished ownership.
        with pytest.raises(RewrapRefused):
            await rewrap_identity_reserved(db, new, old, item, lease)
        # Simulate terminal error after the committed batch (not a real upstream call).
        # Use the actual queue finish path; retained identity may remain after failure.
        async with db.in_tenant(spec.tenant_id) as tx:
            await tx.execute(
                """UPDATE df.master_sync_runs SET status='failed',finished_at=clock_timestamp()
                   WHERE id=$1""",
                rid,
            )
            assert await finish(tx, job, "failed")
        before = await _rows(db, item)
        outsider = await new_tenant(db)
        for wrong in (
            replace(item, tenant=outsider),
            replace(item, mapping_id=uuid4()),
            replace(item, digest=bytes(32)),
        ):
            with pytest.raises(RewrapRefused):
                await rewrap_identity_reserved(db, new, old, wrong, lease)
        with pytest.raises(RewrapRefused):
            await rewrap_identity_reserved(db, old, new, item, lease)
        with pytest.raises(RewrapRefused):
            await rewrap_identity_reserved(db, new, old, item, replace(lease, attempts=99))
        async with db.in_tenant(spec.tenant_id) as tx:
            await tx.execute("UPDATE df.master_syncs SET owner_id=$2 WHERE id=$1", spec.id, uuid4())
        with pytest.raises(RewrapRefused):
            await rewrap_identity_reserved(db, new, old, item, lease)
        async with db.in_tenant(spec.tenant_id) as tx:
            await tx.execute(
                "UPDATE df.master_syncs SET owner_id=$2 WHERE id=$1", spec.id, spec.owner_id
            )
        # The old wrap and metadata survive all negative checks.
        for first, last in zip(before, await _rows(db, item), strict=True):
            _same(first, last)
        # Actual post-CAS lease expiry must roll back the exact identity row.
        async with db.in_tenant(spec.tenant_id) as tx:
            deadline = await tx.fetchval(
                """UPDATE df.df_jobs SET locked_until=clock_timestamp()+interval '3 seconds'
                   WHERE id=$1 RETURNING locked_until""",
                worker.id,
            )
        actual = _same_epoch
        calls = 0

        async def wait_after_real_cas(
            tx: Tx,
            current: Secret,
            previous: Secret,
            initial: EpochKeyring,
        ) -> None:
            nonlocal calls
            await actual(tx, current, previous, initial)
            calls += 1
            if calls == 2:
                assert (
                    await tx.fetchval(
                        """SELECT identity_material_kek_id FROM df.master_sync_state
                       WHERE master_sync_id=$1 AND identity_digest=$2""",
                        item.mapping_id,
                        item.digest,
                    )
                    == 2
                )
                now = await tx.fetchval("SELECT clock_timestamp()")
                await asyncio.sleep(max(0.0, (deadline - now).total_seconds()) + 0.1)

        with monkeypatch.context() as patch:
            patch.setattr(reserved, "_same_epoch", wait_after_real_cas)
            with pytest.raises(RewrapRefused):
                await rewrap_identity_reserved(db, new, old, item, lease)
        assert calls == 2
        for first, last in zip(before, await _rows(db, item), strict=True):
            _same(first, last)
        resumed = await claim(db, ["credential_rewrap"], 4, "synthetic-rewrap:2")
        assert resumed is not None and resumed.id == worker.id
        worker = resumed
        lease = ReservedLease(worker.id, worker.locked_by, worker.attempts)
        assert await rewrap_identity_reserved(db, new, old, item, lease) == "rewrapped"
        after = await _rows(db, item)
        wrap = frozenset(
            {
                "identity_material_kek_id",
                "identity_material_wrapped_dek",
                "identity_material_dek_nonce",
            }
        )
        _same(before[0], after[0], wrap)
        _same(before[1], after[1])
        _same(before[2], after[2])
        assert after[0]["identity_material_kek_id"] == 2
        assert await rewrap_identity_reserved(db, new, old, item, lease) == "already_current"
        for first, last in zip(after, await _rows(db, item), strict=True):
            _same(first, last)
        # Independent test-owned reader verifies only synthetic business data.
        result = await read_missing_identity_material(
            db, mapping, (digest,), new, master_key_previous=old
        )
        if result != ({"code": "local-only"},):
            raise AssertionError("synthetic retained identity changed")
        async with db.in_tenant(spec.tenant_id) as tx:
            await tx.execute(
                "UPDATE df.df_jobs SET locked_until=clock_timestamp()-interval '1 second' "
                "WHERE id=$1",
                worker.id,
            )
        with pytest.raises(RewrapRefused):
            await rewrap_identity_reserved(db, new, old, item, lease)
        for first, last in zip(after, await _rows(db, item), strict=True):
            _same(first, last)

    run(with_db(migrated_db, body))
