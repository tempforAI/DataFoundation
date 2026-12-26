"""Prospective ordinary synthetic follow-up fixtures, no product registration.

Called only after the real owned first publication, receipt, and distinct
actual manual queue claim. The source owner mutations below belong solely to
the already fresh, local fixture database. Existing products remain read-only.
"""

from __future__ import annotations

from copy import copy
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import asyncpg
import pytest

from datafoundation.config import Settings
from datafoundation.engine.lake_mount import (
    open_reserved_local_lake,
    open_reserved_readonly_worker_lake,
)
from datafoundation.engine.lake_sync_initial import InitialFullWitness
from datafoundation.engine.lake_sync_initial_verify import (
    VerifiedInitialSnapshot,
    verify_initial_snapshot,
)
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid
from datafoundation.pipeline.sync_existing_full_admission import (
    ExistingFullAdmission,
    prepare_existing_full_admission,
)
from datafoundation.pipeline.sync_existing_full_carrier import _claim_existing_full_input
from datafoundation.pipeline.sync_existing_full_held_prior import _observe_existing_prior_held
from datafoundation.pipeline.sync_existing_full_prior import (
    ExistingPriorUnconfirmed,
    observe_reserved_existing_initial,
)
from datafoundation.pipeline.sync_existing_full_reader import read_existing_full_source
from datafoundation.policy.service import _bump
from datafoundation.store.lake_prepare import prepare_local_lake
from datafoundation.store.lake_write_lock import RawLakeWriterKey
from tests.live.engine.test_lake_native_mount import _spec


def _spill_absent(tmp_path: Path, admitted: ExistingFullAdmission) -> None:
    # Additional actual owned directory observation; physical source/PG
    # peer closure is independently checked, not inferred from absence.
    spill = tmp_path / "tmp" / "worker" / str(admitted.tenant) / str(admitted.job_id)
    assert not spill.exists() and not spill.is_symlink()


async def _pristine(ctx: JobContext, admitted: ExistingFullAdmission) -> None:
    async with ctx.tenant() as tx:
        assert (
            await tx.fetchval(
                """SELECT status='running' AND rows_read=0 AND rows_inserted=0
                      AND cardinality(snapshot_ids)=0 AND chunks_done=0
               FROM df.sync_runs WHERE id=$1""",
                admitted.run_id,
            )
            is True
        )
        assert (
            await tx.fetchval(
                "SELECT status='running' AND result IS NULL FROM df.df_jobs WHERE id=$1",
                admitted.job_id,
            )
            is True
        )
        assert (
            await tx.fetchval("SELECT last_run_id FROM df.syncs WHERE id=$1", admitted.sync_id)
            == admitted.history.run_id
        )
        assert (
            await tx.fetchval(
                "SELECT count(*) FROM df.sync_initial_attempts WHERE sync_id=$1", admitted.sync_id
            )
            == 1
        )
        assert (
            await tx.fetchval(
                "SELECT count(*) FROM df.sync_initial_publication_receipts WHERE attempt_id=$1",
                admitted.history.attempt_id,
            )
            == 1
        )
        assert (
            await tx.fetchval(
                """SELECT count(*) FROM df.datasets WHERE kind='lake' AND id=$1
               AND last_snapshot_id=$2 AND row_estimate=$3""",
                admitted.history.target_id,
                admitted.history.snapshot_id,
                admitted.history.row_count,
            )
            == 1
        )


async def _native_old(
    ctx: JobContext,
    settings: Settings,
    worker: WorkerSnapshotSettings,
    tmp_path: Path,
    admitted: ExistingFullAdmission,
    witness: InitialFullWitness,
) -> VerifiedInitialSnapshot:
    prepared = await prepare_local_lake(
        ctx.db,
        settings,
        admitted.tenant,
        intent="open",
        reserved_native_test=True,
    )
    async with open_reserved_readonly_worker_lake(
        _spec(tmp_path, worker.extension_dir, admitted.tenant),
        prepared,
    ) as con:
        actual = verify_initial_snapshot(
            con,
            witness,
            admitted.definition,
            sync_id=UUID(str(admitted.sync_id)),
        )
        assert con.execute("SELECT id,amount FROM lake.raw.raw_orders ORDER BY id").fetchall() == [
            (1, Decimal("12.99")),
            (2, Decimal("22.99")),
        ]
        return actual


async def exercise_existing_source_eof(
    ctx: JobContext,
    settings: Settings,
    worker: WorkerSnapshotSettings,
    tmp_path: Path,
    admitted: ExistingFullAdmission,
    witness: InitialFullWitness,
    source_admin_dsn: str,
    own_database: str,
    reader_role: str,
) -> None:
    # The existing target() fixture makes a unique disposable database and
    # read-only reader role. All owner mutations are normal source data edits,
    # never privileges/identity changes, and never user/remote data.
    assert own_database.startswith("customer_") and reader_role.startswith("reader_")
    admin = await asyncpg.connect(source_admin_dsn, database=own_database)
    try:

        async def source_sessions() -> int:
            actual = await admin.fetchval(
                """SELECT count(*) FROM pg_stat_activity
                   WHERE datname=current_database() AND usename=$1""",
                reader_role,
            )
            assert isinstance(actual, int)
            return actual

        assert await source_sessions() == 0
        await admin.execute(
            "INSERT INTO public.orders(id,amount,note) VALUES($1,$2,$3)",
            3,
            Decimal("33.99"),
            "three",
        )
        complete = await read_existing_full_source(ctx, settings, worker, admitted)
        assert complete.admission == admitted and complete.retained_bytes > 0
        assert tuple(sorted(complete.rows, key=lambda row: str(row[0]))) == (
            (1, Decimal("12.99")),
            (2, Decimal("22.99")),
            (3, Decimal("33.99")),
        )
        # The actual reader result is an internal one-use provenance, not a
        # capability to write. A copied observation cannot transfer ownership.
        copied = copy(complete)
        with pytest.raises(SyncAdmissionInvalid, match="sync_existing_full_input_unissued"):
            _claim_existing_full_input(ctx, settings, copied)
        assert _claim_existing_full_input(ctx, settings, complete) is complete
        with pytest.raises(SyncAdmissionInvalid, match="sync_existing_full_input_unissued"):
            _claim_existing_full_input(ctx, settings, complete)
        # Check actual distinct source sessions after returned physical close.
        assert await source_sessions() == 0
        _spill_absent(tmp_path, admitted)
        await _pristine(ctx, admitted)
        initial = await _native_old(ctx, settings, worker, tmp_path, admitted, witness)
        assert initial.rows == 2

        await admin.execute("DELETE FROM public.orders")
        assert await admin.fetchval("SELECT count(*) FROM public.orders") == 0
        empty = await read_existing_full_source(ctx, settings, worker, admitted)
        assert empty.admission == admitted and empty.rows == () and empty.retained_bytes == 0
        assert _claim_existing_full_input(ctx, settings, empty) is empty
        with pytest.raises(SyncAdmissionInvalid, match="sync_existing_full_input_unissued"):
            _claim_existing_full_input(ctx, settings, empty)
        assert await source_sessions() == 0
        _spill_absent(tmp_path, admitted)
        await _pristine(ctx, admitted)

        # Actual complete-source cap, not metadata estimate or partial page.
        assert admitted.plan.max_rows == 10_000
        await admin.execute(
            """INSERT INTO public.orders(id,amount,note)
               SELECT i, 1.25, 'synthetic' FROM generate_series(1,10001) AS i"""
        )
        assert await admin.fetchval("SELECT count(*) FROM public.orders") == 10_001
        with pytest.raises(SyncAdmissionInvalid, match="sync_source_too_large"):
            await read_existing_full_source(ctx, settings, worker, admitted)
        assert await source_sessions() == 0
        _spill_absent(tmp_path, admitted)
        await _pristine(ctx, admitted)

        # Actual current owner denied before a reserved read result exists;
        # no local fabricated authority or caller supplied EOF.
        assert admitted.owner.user_id is not None
        await admin.execute("DELETE FROM public.orders WHERE id>2")
        async with ctx.tenant() as tx:
            await tx.execute(
                "UPDATE df.org_members SET status='disabled' WHERE id=$1",
                admitted.owner.user_id,
            )
            await _bump(tx, admitted.tenant)
        with pytest.raises(SyncAdmissionInvalid):
            await read_existing_full_source(ctx, settings, worker, admitted)
        assert await source_sessions() == 0
        _spill_absent(tmp_path, admitted)
        # Restore only the fixture's own synthetic owner, not any other grant.
        async with ctx.tenant() as tx:
            await tx.execute(
                "UPDATE df.org_members SET status='active' WHERE id=$1",
                admitted.owner.user_id,
            )
            await _bump(tx, admitted.tenant)
        fresh = await prepare_existing_full_admission(ctx, settings)
        assert fresh.history == admitted.history and fresh.owner != admitted.owner
        await _pristine(ctx, fresh)
        last = await _native_old(ctx, settings, worker, tmp_path, fresh, witness)
        assert last == initial
    finally:
        await admin.close()


async def _peer_raw_free(metadata_app_dsn: str, admitted: ExistingFullAdmission) -> None:
    peer = await asyncpg.connect(metadata_app_dsn)
    try:
        key = RawLakeWriterKey(admitted.tenant, admitted.definition.target_name).name
        assert await peer.fetchval("SELECT pg_try_advisory_lock(df.advisory_key($1))", key) is True
        assert await peer.fetchval("SELECT pg_advisory_unlock(df.advisory_key($1))", key) is True
    finally:
        await peer.close()


async def exercise_existing_prior_observation(
    ctx: JobContext,
    settings: Settings,
    worker: WorkerSnapshotSettings,
    tmp_path: Path,
    admitted: ExistingFullAdmission,
    witness: InitialFullWitness,
    metadata_app_dsn: str,
) -> None:
    # Actual previous creation is re-observed under a genuine new-run raw
    # lease, observed-only native pin, real owned READ_ONLY mount and close.
    prior = await observe_reserved_existing_initial(ctx, settings, worker, admitted)
    assert prior.admission == admitted and prior.snapshot.witness == witness
    assert prior.snapshot.snapshot_time == admitted.history.snapshot_time
    assert prior.snapshot.rows == admitted.history.row_count == 2
    assert prior.snapshot.file_count == admitted.history.file_count
    assert prior.current_file_bytes == admitted.history.file_bytes and prior.table_count == 1
    await _peer_raw_free(metadata_app_dsn, admitted)
    _spill_absent(tmp_path, admitted)
    await _pristine(ctx, admitted)

    # Ordinary separate table creation on this fixture's own synthetic lake;
    # global latest pin changes legitimately, while its registered historical
    # target/receipt and source plan remain unchanged. C1 must not pretend the
    # old pin is current. No mutation to the registered target or its history.
    prepared = await prepare_local_lake(
        ctx.db,
        settings,
        admitted.tenant,
        intent="open",
        reserved_native_test=True,
    )
    async with open_reserved_local_lake(
        _spec(tmp_path, worker.extension_dir, admitted.tenant),
        prepared,
    ) as con:
        con.execute("CREATE TABLE lake.raw.unrelated_followup (id INTEGER)")
        latest = con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
        assert latest is not None and latest[0] > admitted.history.snapshot_id

    # Current metadata still matches, but actual native latest pin must reject.
    assert await prepare_existing_full_admission(ctx, settings) == admitted
    with pytest.raises(ExistingPriorUnconfirmed):
        await observe_reserved_existing_initial(ctx, settings, worker, admitted)
    # Failed observation normal physical cleanup also releases its unused raw
    # lock; actual prior witness is not rewritten or a new try authorized.
    await _peer_raw_free(metadata_app_dsn, admitted)
    _spill_absent(tmp_path, admitted)
    await _pristine(ctx, admitted)
    prepared = await prepare_local_lake(
        ctx.db,
        settings,
        admitted.tenant,
        intent="open",
        reserved_native_test=True,
    )
    async with open_reserved_readonly_worker_lake(
        _spec(tmp_path, worker.extension_dir, admitted.tenant),
        prepared,
    ) as con:
        assert con.execute("SELECT id,amount FROM lake.raw.raw_orders ORDER BY id").fetchall() == [
            (1, Decimal("12.99")),
            (2, Decimal("22.99")),
        ]
        assert (
            con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
            == latest
        )
        assert con.execute(
            "SELECT schema_id,table_id,table_uuid "
            "FROM ducklake_table_info('lake') WHERE table_name=?",
            ["raw_orders"],
        ).fetchall() == [
            (witness.target.schema_id, witness.target.table_id, witness.target.table_uuid)
        ]


async def exercise_existing_held_prior(
    ctx: JobContext,
    settings: Settings,
    worker: WorkerSnapshotSettings,
    tmp_path: Path,
    admitted: ExistingFullAdmission,
    witness: InitialFullWitness,
    metadata_app_dsn: str,
) -> None:
    # Actual source EOF and actual prior re-attestation within a single
    # private raw-control owner. The yielded object carries no raw handle.
    await _peer_raw_free(metadata_app_dsn, admitted)
    async with _observe_existing_prior_held(ctx, settings, worker, admitted) as held:
        assert held.source.admission is admitted
        assert tuple(sorted(held.source.rows, key=lambda row: str(row[0]))) == (
            (1, Decimal("12.99")),
            (2, Decimal("22.99")),
        )
        assert held.source.retained_bytes > 0
        assert held.prior.admission == admitted and held.prior.snapshot.witness == witness
        assert held.prior.snapshot.snapshot_time == admitted.history.snapshot_time
        assert held.prior.snapshot.rows == admitted.history.row_count == 2
        assert held.prior.snapshot.file_count == admitted.history.file_count
        assert held.prior.current_file_bytes == admitted.history.file_bytes
        assert held.prior.table_count == 1
        await held._verify_current()
        peer = await asyncpg.connect(metadata_app_dsn)
        try:
            key = RawLakeWriterKey(admitted.tenant, admitted.definition.target_name).name
            # C native read has actually closed but the same control owner
            # remains held; an ordinary independent session cannot acquire.
            assert (
                await peer.fetchval("SELECT pg_try_advisory_lock(df.advisory_key($1))", key)
                is False
            )
            await held._verify_current()
        finally:
            await peer.close()
        _spill_absent(tmp_path, admitted)
        await _pristine(ctx, admitted)
    # Normal scope exit actually releases the unbound control owner, which a
    # distinct real backend can now acquire. Detached facts do not regrant it.
    await _peer_raw_free(metadata_app_dsn, admitted)
    with pytest.raises(ExistingPriorUnconfirmed):
        await held._verify_current()
    _spill_absent(tmp_path, admitted)
    await _pristine(ctx, admitted)
    observed = await _native_old(ctx, settings, worker, tmp_path, admitted, witness)
    assert observed == held.prior.snapshot
