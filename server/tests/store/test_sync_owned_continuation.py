"""Pure carrier/state refusal only; these synthetic receipts prove no closure.

Future live integration must issue through the actual owned coordinator, not
these fixtures, after real C/native and raw-control receipts. No PG or native
operation is exercised by this module.
"""

from dataclasses import replace
from typing import cast
from uuid import uuid4

import pytest

from datafoundation.engine.lake_sync_append import LakeTarget
from datafoundation.engine.lake_sync_full import FullCommit
from datafoundation.engine.lake_sync_initial import InitialFullWitness
from datafoundation.engine.lake_writer_lifecycle import (
    InitialWriterUnconfirmed,
    ReservedInitialWriterLifecycle,
    _ControlCloseObservation,
    _MountCloseObservation,
)
from datafoundation.pipeline.raw_initial_writer_plan import bind_committed_initial_start
from datafoundation.pipeline.sync_owned_continuation import (
    _claim_owned_continuation,
    _issue_owned_continuation,
)
from tests.store.test_raw_initial_writer_lifecycle import _plan


def _fixture() -> tuple[ReservedInitialWriterLifecycle, InitialFullWitness, str]:
    plan, start = _plan()
    owner = ReservedInitialWriterLifecycle(bind_committed_initial_start(plan, start))
    witness = InitialFullWitness(
        LakeTarget(start.admission.tenant, start.target_dataset_id, "orders", 1, 2, uuid4()),
        1,
        FullCommit(
            start.admission.run_id,
            start.target_dataset_id,
            start.admission.definition.digest(),
            0,
            start.input_rows,
        ),
    )
    return owner, witness, "df-lake-c-" + uuid4().hex


def _complete_fixture(
    owner: ReservedInitialWriterLifecycle, witness: InitialFullWitness, nonce: str
) -> None:
    owner._observe_mount_application(nonce)
    owner._before_invocation()
    owner._observe_native_witness(witness)
    attempt = owner._started.started.id
    owner._observe_mount_close(_MountCloseObservation(owner._owner_token, attempt, nonce))
    owner._observe_control_close(_ControlCloseObservation(owner._owner_token, attempt))


def test_exact_carrier_once_and_copy_refused() -> None:
    owner, witness, nonce = _fixture()
    _complete_fixture(owner, witness, nonce)
    with pytest.raises(InitialWriterUnconfirmed):
        _issue_owned_continuation(owner, replace(witness))
    continuation = _issue_owned_continuation(owner, witness)
    with pytest.raises(InitialWriterUnconfirmed):
        _issue_owned_continuation(owner, witness)
    with pytest.raises(InitialWriterUnconfirmed):
        _claim_owned_continuation(replace(continuation))
    start, observed = _claim_owned_continuation(continuation)
    assert start is owner._started
    assert observed is witness
    with pytest.raises(InitialWriterUnconfirmed):
        _claim_owned_continuation(continuation)
    with pytest.raises(InitialWriterUnconfirmed):
        _issue_owned_continuation(owner, witness)


def test_missing_and_wrong_receipts_cannot_issue() -> None:
    owner, witness, nonce = _fixture()
    with pytest.raises(InitialWriterUnconfirmed):
        _issue_owned_continuation(owner, witness)
    owner._observe_mount_application(nonce)
    owner._before_invocation()
    owner._observe_native_witness(witness)
    attempt = owner._started.started.id
    with pytest.raises(InitialWriterUnconfirmed):
        _issue_owned_continuation(owner, witness)
    owner._observe_mount_close(_MountCloseObservation(owner._owner_token, attempt, nonce))
    with pytest.raises(InitialWriterUnconfirmed):
        _issue_owned_continuation(owner, witness)
    owner._observe_control_close(_ControlCloseObservation(owner._owner_token, attempt))
    other, _, _ = _fixture()
    # Synthetic corrupted/foreign receipt, not an actual control receipt.
    owner._control_close = _ControlCloseObservation(other._owner_token, attempt)
    with pytest.raises(InitialWriterUnconfirmed):
        _issue_owned_continuation(owner, witness)


def test_late_interruption_consumes_without_continuing() -> None:
    owner, witness, nonce = _fixture()
    _complete_fixture(owner, witness, nonce)
    continuation = _issue_owned_continuation(owner, witness)
    owner._observe_interrupt_or_failure()
    with pytest.raises(InitialWriterUnconfirmed):
        _claim_owned_continuation(continuation)
    with pytest.raises(InitialWriterUnconfirmed):
        _claim_owned_continuation(continuation)
    with pytest.raises(InitialWriterUnconfirmed):
        _issue_owned_continuation(owner, witness)


def test_no_invoked_witness_and_unissued_carrier_refused() -> None:
    owner, witness, nonce = _fixture()
    owner._observe_mount_application(nonce)
    attempt = owner._started.started.id
    owner._observe_mount_close(_MountCloseObservation(owner._owner_token, attempt, nonce))
    owner._observe_control_close(_ControlCloseObservation(owner._owner_token, attempt))
    with pytest.raises(InitialWriterUnconfirmed):
        _issue_owned_continuation(owner, witness)
    # Wrong object and no genuine invocation/bound witness.
    forged = cast(ReservedInitialWriterLifecycle, object())
    with pytest.raises(InitialWriterUnconfirmed):
        _issue_owned_continuation(forged, witness)


def test_receipt_replacement_after_issuance_refused() -> None:
    owner, witness, nonce = _fixture()
    _complete_fixture(owner, witness, nonce)
    continuation = _issue_owned_continuation(owner, witness)
    # Same values but not the actual observation previously captured.
    owner._mount_close = _MountCloseObservation(
        owner._owner_token, owner._started.started.id, nonce
    )
    with pytest.raises(InitialWriterUnconfirmed):
        _claim_owned_continuation(continuation)
    with pytest.raises(InitialWriterUnconfirmed):
        _claim_owned_continuation(continuation)
