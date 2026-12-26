"""Pure lifecycle shape checks only; receipts below are NOT native proofs."""

from dataclasses import replace
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, load_settings
from datafoundation.connect.credentials import CredentialEpoch
from datafoundation.connect.native_identity import DatabaseIdentity, RelationIdentity
from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.lake_sync_append import LakeTarget
from datafoundation.engine.lake_sync_full import FullCommit
from datafoundation.engine.lake_sync_initial import InitialFullWitness
from datafoundation.engine.lake_writer_lifecycle import (
    Disposition,
    InitialWriterUnconfirmed,
    ReservedInitialWriterLifecycle,
    _ControlCloseObservation,
    _MountCloseObservation,
)
from datafoundation.gateway.registry import PostgresBinding
from datafoundation.gateway.rewrite import Rewritten
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.raw_initial_writer_plan import (
    RawInitialWriterPlan,
    bind_committed_initial_start,
    build_raw_initial_writer_plan,
)
from datafoundation.pipeline.sync_admission import SyncAdmission, SyncAdmissionInvalid
from datafoundation.pipeline.sync_initial_attempt import StartedInitialSync
from datafoundation.pipeline.sync_reader import CompleteSyncInput
from datafoundation.store import Database
from tests.pipeline.test_sync_definition import NOW, PRINCIPAL, SOURCE, TENANT, define
from tests.support.env import base_env


def _plan() -> tuple[RawInitialWriterPlan, StartedInitialSync]:
    definition = define({"target_name": "orders", "mode": "full"})
    sync, run, job_id = uuid4(), uuid4(), uuid4()
    job = Job(job_id, TENANT, "sync_run", sync, {"run_id": str(run)}, 1, 4, "fixture")
    ctx = JobContext(cast(Database, object()), job, SYSTEM_CLOCK)
    settings = load_settings(base_env(DF_TIER="2"), Role.WORKER, phase=2)
    spec = SnapshotSpec(
        Path(settings.data_dir),
        Path("/synthetic"),
        TENANT,
        role="worker",
        job_id=job_id,
        preload=("postgres", "ducklake"),
    )
    admission = SyncAdmission(
        TENANT,
        sync,
        run,
        job_id,
        1,
        PRINCIPAL,
        NOW,
        NOW,
        None,
        definition,
        PostgresBinding(
            TENANT,
            uuid4(),
            SOURCE,
            1,
            RelationIdentity(DatabaseIdentity("123456789", 10), 11).bind(1),
        ),
        CredentialEpoch("stable", 2, 1, 1, None),
        Rewritten("synthetic-not-executed", 100, (), {}, ()),
        tuple(c.target for c in definition.columns),
    )
    source = CompleteSyncInput(admission, ((1, 2),), 128)
    plan = build_raw_initial_writer_plan(ctx, settings, spec, source)
    started = StartedInitialSync(uuid4(), uuid4(), admission, 1, 128)
    return plan, started


def _expect_disposition(lifecycle: ReservedInitialWriterLifecycle, expected: Disposition) -> None:
    assert lifecycle.disposition is expected


def test_typed_started_plan_and_witness_shape() -> None:
    plan, started = _plan()
    assert plan.key.name.endswith(":raw.orders")
    with pytest.raises(SyncAdmissionInvalid):
        bind_committed_initial_start(plan, replace(started, input_rows=2))
    bound = bind_committed_initial_start(plan, started)
    lifecycle = ReservedInitialWriterLifecycle(bound)
    _expect_disposition(lifecycle, Disposition.KEEP_CHARGED_CLOSE_UNCONFIRMED)
    with pytest.raises(InitialWriterUnconfirmed):
        lifecycle._before_invocation()
    nonce = "df-lake-c-" + uuid4().hex
    lifecycle._observe_mount_application(nonce)
    lifecycle._before_invocation()
    with pytest.raises(InitialWriterUnconfirmed):
        lifecycle._before_invocation()
    target = LakeTarget(TENANT, started.target_dataset_id, "orders", 1, 2, uuid4())
    commit = FullCommit(
        started.admission.run_id,
        started.target_dataset_id,
        started.admission.definition.digest(),
        0,
        1,
    )
    lifecycle._observe_native_witness(InitialFullWitness(target, 1, commit))
    with pytest.raises(InitialWriterUnconfirmed):
        lifecycle._observe_control_close(
            _ControlCloseObservation(lifecycle._owner_token, started.id)
        )
    with pytest.raises(InitialWriterUnconfirmed):
        lifecycle._observe_mount_close(_MountCloseObservation(object(), started.id, nonce))
    # Actual receipt producers do not exist yet. Synthetic shape-only receipts.
    lifecycle._observe_mount_close(
        _MountCloseObservation(lifecycle._owner_token, started.id, nonce)
    )
    _expect_disposition(lifecycle, Disposition.KEEP_CHARGED_CLOSE_UNCONFIRMED)
    lifecycle._observe_control_close(_ControlCloseObservation(lifecycle._owner_token, started.id))
    _expect_disposition(lifecycle, Disposition.INTERNAL_WITNESS_RECHECK_REQUIRED)
    lifecycle._observe_interrupt_or_failure()
    _expect_disposition(lifecycle, Disposition.RECONCILE_STARTED)


def test_no_witness_never_becomes_retry_or_success() -> None:
    plan, started = _plan()
    lifecycle = ReservedInitialWriterLifecycle(bind_committed_initial_start(plan, started))
    nonce = "df-lake-c-" + uuid4().hex
    lifecycle._observe_mount_application(nonce)
    lifecycle._before_invocation()
    lifecycle._observe_interrupt_or_failure()
    lifecycle._observe_mount_close(
        _MountCloseObservation(lifecycle._owner_token, started.id, nonce)
    )
    lifecycle._observe_control_close(_ControlCloseObservation(lifecycle._owner_token, started.id))
    _expect_disposition(lifecycle, Disposition.RECONCILE_STARTED)
