"""Private one-use continuation of the actual reserved initial native owner.

Only the trusted owned coordinator may issue this continuation, after its
actual mount/control cleanup and final authority check. Python-private state is
not a security boundary against privileged code in this process. This module
does not prove physical closure, authorize a new lease, publish metadata, or
recover a durable journal after a crash.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock
from weakref import ReferenceType, WeakKeyDictionary, ref

from datafoundation.engine.lake_sync_initial import InitialFullWitness
from datafoundation.engine.lake_writer_lifecycle import (
    Disposition,
    InitialWriterUnconfirmed,
    ReservedInitialWriterLifecycle,
    _ControlCloseObservation,
    _MountCloseObservation,
)
from datafoundation.pipeline.raw_initial_writer_plan import StartedRawInitialWriter


@dataclass(frozen=True, repr=False, eq=False)
class _OwnedInitialContinuation:
    _owner: ReservedInitialWriterLifecycle = field(repr=False)
    _started: StartedRawInitialWriter = field(repr=False)
    _owner_token: object = field(repr=False)
    _mount_close: _MountCloseObservation = field(repr=False)
    _control_close: _ControlCloseObservation = field(repr=False)
    _witness: InitialFullWitness = field(repr=False)


# A weak key avoids retaining completed native owners. A weak value avoids
# retaining its key through a continuation. None is a permanent consumed
# marker for as long as that particular owner lives. Dropping an unclaimed
# carrier likewise does not make its owner eligible for a second issuance.
_ISSUED: WeakKeyDictionary[
    ReservedInitialWriterLifecycle, ReferenceType[_OwnedInitialContinuation] | None
] = WeakKeyDictionary()
_ISSUE_LOCK = Lock()


def _closed_owner(
    owner: ReservedInitialWriterLifecycle, witness: InitialFullWitness
) -> tuple[_MountCloseObservation, _ControlCloseObservation]:
    if type(owner) is not ReservedInitialWriterLifecycle:
        raise InitialWriterUnconfirmed()
    mount, control = owner._mount_close, owner._control_close
    if (
        type(owner._started) is not StartedRawInitialWriter
        or type(witness) is not InitialFullWitness
        or owner._witness is not witness
        or not owner._invoked
        or owner._interrupted
        or owner._mount_never_opened is not None
        or owner.disposition is not Disposition.INTERNAL_WITNESS_RECHECK_REQUIRED
        or type(mount) is not _MountCloseObservation
        or type(control) is not _ControlCloseObservation
        or owner._native_application is None
        or mount.owner_token is not owner._owner_token
        or control.owner_token is not owner._owner_token
        or mount.attempt_id != owner._started.started.id
        or control.attempt_id != owner._started.started.id
        or mount.native_application != owner._native_application
    ):
        # No-open cleanup is not the actual invoked-mount receipt. Interrupted
        # or receipt-less owners are never allowed to continue publication.
        raise InitialWriterUnconfirmed()
    return mount, control


def _issue_owned_continuation(
    owner: ReservedInitialWriterLifecycle, witness: InitialFullWitness
) -> _OwnedInitialContinuation:
    """Trusted coordinator only; no caller-supplied cleanup facts or booleans."""
    with _ISSUE_LOCK:
        mount, control = _closed_owner(owner, witness)
        if owner in _ISSUED:
            raise InitialWriterUnconfirmed()
        continuation = _OwnedInitialContinuation(
            owner, owner._started, owner._owner_token, mount, control, witness
        )
        _ISSUED[owner] = ref(continuation)
        return continuation


def _claim_owned_continuation(
    continuation: _OwnedInitialContinuation,
) -> tuple[StartedRawInitialWriter, InitialFullWitness]:
    """Consume synchronously, before any publication await.

    A failed validation after consumption is a reconciliation outcome, never a
    new authorization to rerun the native writer. The caller still must check
    the real journal/current lease, physical guard, native snapshot and policy.
    """
    if type(continuation) is not _OwnedInitialContinuation:
        raise InitialWriterUnconfirmed()
    owner = continuation._owner
    if type(owner) is not ReservedInitialWriterLifecycle:
        raise InitialWriterUnconfirmed()
    with _ISSUE_LOCK:
        issued = _ISSUED.get(owner)
        if issued is None or issued() is not continuation:
            raise InitialWriterUnconfirmed()
        _ISSUED[owner] = None
        mount, control = _closed_owner(owner, continuation._witness)
        if (
            owner._started is not continuation._started
            or owner._owner_token is not continuation._owner_token
            or mount is not continuation._mount_close
            or control is not continuation._control_close
        ):
            raise InitialWriterUnconfirmed()
        return continuation._started, continuation._witness
