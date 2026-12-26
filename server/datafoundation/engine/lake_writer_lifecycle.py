"""Conservative native writer lifecycle value/state interface only.

No session, native owner or closure receipt producer is implemented. A future
actual C mount owner, not a request or a claimed boolean, must issue receipts
after its real connection has closed, nonce sessions are zero, its guard/CA
and owned spill are closed. This module grants no native or publication right.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import UUID

from datafoundation.engine.lake_sync_initial import InitialFullWitness
from datafoundation.pipeline.raw_initial_writer_plan import StartedRawInitialWriter

_NONCE = re.compile(r"df-lake-c-[0-9a-f]{32}\Z")


class InitialWriterUnconfirmed(RuntimeError):
    def __init__(self) -> None:
        super().__init__("sync_commit_unconfirmed")


class Disposition(StrEnum):
    # A started 0021 row exists in every lifecycle. There is deliberately no
    # retry, published, committed-job-success or automatic adoption state.
    KEEP_CHARGED_CLOSE_UNCONFIRMED = "keep_charged_close_unconfirmed"
    RECONCILE_STARTED = "reconcile_started"
    INTERNAL_WITNESS_RECHECK_REQUIRED = "internal_witness_recheck_required"


@dataclass(frozen=True, repr=False)
class _MountCloseObservation:
    """Future exact-owner C lifecycle receipt, not a proof-producing API.

    Only actual trusted mount cleanup may construct this observation using
    its own owner token after real native close and same nonce zero, held
    guard/CA/path/spill closure. It is intentionally not emitted here.
    """

    owner_token: object = field(repr=False)
    attempt_id: UUID
    native_application: str = field(repr=False)


@dataclass(frozen=True, repr=False)
class _MountNeverOpenedObservation:
    """Actual C entry closed before taking prepared material or invoking factory."""

    owner_token: object = field(repr=False)
    attempt_id: UUID
    entry_token: object = field(repr=False)


@dataclass(frozen=True, repr=False)
class _ControlCloseObservation:
    """Future actual raw guard unlock/backend-close observation for same owner."""

    owner_token: object = field(repr=False)
    attempt_id: UUID


class ReservedInitialWriterLifecycle:
    """Track a single started attempt; no native operations or auto recovery.

    Internal-only process state. It does not replace the append-only durable
    0021 row. No state produced here may authorize a new native attempt or
    metadata publication after crash, missing witness, or uncertain cleanup.
    """

    def __init__(self, started: StartedRawInitialWriter) -> None:
        if type(started) is not StartedRawInitialWriter:
            raise InitialWriterUnconfirmed()
        self._started = started
        self._owner_token = object()
        self._bound_db: object | None = None
        self._c_entry: object | None = None
        self._native_application: str | None = None
        self._invoked = False
        self._interrupted = False
        self._mount_close: _MountCloseObservation | None = None
        self._mount_never_opened: _MountNeverOpenedObservation | None = None
        self._control_close: _ControlCloseObservation | None = None
        self._witness: InitialFullWitness | None = None

    def _claim_c_entry(self) -> object:
        """Consume the actual bound owner's private C entry once."""
        if (
            self._bound_db is None
            or self._c_entry is not None
            or self._native_application is not None
            or self._invoked
            or self._interrupted
            or self._witness is not None
            or self._mount_close is not None
            or self._mount_never_opened is not None
            or self._control_close is not None
        ):
            raise InitialWriterUnconfirmed()
        self._c_entry = object()
        return self._c_entry

    def _observe_mount_never_opened(self, receipt: _MountNeverOpenedObservation) -> None:
        """Only actual C pre-take cleanup can issue this distinct observation."""
        if (
            type(receipt) is not _MountNeverOpenedObservation
            or receipt.owner_token is not self._owner_token
            or receipt.attempt_id != self._started.started.id
            or self._c_entry is None
            or receipt.entry_token is not self._c_entry
            or self._native_application is not None
            or self._invoked
            or self._witness is not None
            or self._mount_close is not None
            or self._mount_never_opened is not None
            or self._control_close is not None
        ):
            raise InitialWriterUnconfirmed()
        self._interrupted = True
        self._mount_never_opened = receipt

    def _observe_mount_application(self, application: str) -> None:
        # Future actual C owner supplies the nonce it used on native ATTACH,
        # not a caller-selected name. No native success is asserted here.
        if (
            self._native_application is not None
            or type(application) is not str
            or not _NONCE.fullmatch(application)
            or self._mount_never_opened is not None
            or self._control_close is not None
        ):
            raise InitialWriterUnconfirmed()
        self._native_application = application

    def _before_invocation(self) -> None:
        if (
            self._native_application is None
            or self._invoked
            or self._interrupted
            or self._mount_close is not None
            or self._mount_never_opened is not None
            or self._control_close is not None
        ):
            raise InitialWriterUnconfirmed()
        self._invoked = True

    def _observe_interrupt_or_failure(self) -> None:
        # Even if a native commit witness later arrives, a lost lease/guard/
        # cancellation still requires explicit current reconciliation.
        self._interrupted = True

    def _observe_native_witness(self, witness: InitialFullWitness) -> None:
        start = self._started.started
        admitted = start.admission
        if (
            not self._invoked
            or self._witness is not None
            or self._mount_close is not None
            or self._control_close is not None
            or type(witness) is not InitialFullWitness
            or witness.target.tenant_id != admitted.tenant
            or witness.target.dataset_id != start.target_dataset_id
            or witness.target.name != admitted.definition.target_name
            or type(witness.snapshot_id) is not int
            or witness.snapshot_id < 1
            or witness.commit.run_id != admitted.run_id
            or witness.commit.target_id != start.target_dataset_id
            or witness.commit.definition_digest != admitted.definition.digest()
            or witness.commit.previous_rows != 0
            or witness.commit.current_rows != start.input_rows
        ):
            raise InitialWriterUnconfirmed()
        self._witness = witness

    def _observe_mount_close(self, receipt: _MountCloseObservation) -> None:
        if (
            type(receipt) is not _MountCloseObservation
            or receipt.owner_token is not self._owner_token
            or receipt.attempt_id != self._started.started.id
            or receipt.native_application != self._native_application
            or self._native_application is None
            or self._mount_close is not None
            or self._mount_never_opened is not None
            or self._control_close is not None
        ):
            raise InitialWriterUnconfirmed()
        self._mount_close = receipt

    def _observe_control_close(self, receipt: _ControlCloseObservation) -> None:
        # A PG control session may vanish independently of native activity.
        # Never accept its observation until the actual mount owner closes.
        if (
            type(receipt) is not _ControlCloseObservation
            or receipt.owner_token is not self._owner_token
            or receipt.attempt_id != self._started.started.id
            or (self._mount_close is None and self._mount_never_opened is None)
            or self._control_close is not None
        ):
            raise InitialWriterUnconfirmed()
        self._control_close = receipt

    @property
    def disposition(self) -> Disposition:
        if (
            self._mount_close is None and self._mount_never_opened is None
        ) or self._control_close is None:
            return Disposition.KEEP_CHARGED_CLOSE_UNCONFIRMED
        if self._mount_never_opened is not None or self._interrupted or self._witness is None:
            return Disposition.RECONCILE_STARTED
        # Even a matching native witness with two actual close observations
        # is still merely internal evidence. Recheck real durable journal,
        # current lease/source/target/policy and authorized publication txn.
        return Disposition.INTERNAL_WITNESS_RECHECK_REQUIRED
