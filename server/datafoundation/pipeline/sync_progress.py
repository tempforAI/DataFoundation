"""Conservative reconciliation of durable run state with a native commit witness.

The caller must obtain CommitWitness from the actual current bound lake table,
not from a request or unchecked metadata.  This is a decision primitive, not a
job executor.  It cannot extend leases, write checkpoints or mark a run done.
The v1 native metadata contains no authoritative row counts; these are never
invented during crash recovery.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from datafoundation.pipeline.sync_cursor import Cursor, compare, parse_cursor
from datafoundation.pipeline.sync_witness import CommitWitness

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class ProgressInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("sync_checkpoint_unverified")


def _valid_id(value: object) -> bool:
    return type(value) is UUID and value.int != 0


def _comparison(left: Cursor, right: Cursor) -> int:
    try:
        return compare(left, right)
    except (ValueError, TypeError, OverflowError):
        raise ProgressInvalid() from None


def _checked(cursor: Cursor) -> Cursor:
    try:
        if type(cursor) is not Cursor:
            raise ProgressInvalid()
        return parse_cursor(cursor.kind, cursor.encoded())
    except (ValueError, TypeError, OverflowError):
        raise ProgressInvalid() from None


@dataclass(frozen=True)
class DurableRunCursor:
    """A view of persisted progress, never a claim that it is current or authorized."""

    run_id: UUID
    dataset_id: UUID
    definition_digest: str = field(repr=False)
    mode: Literal["incremental", "merge"]
    before: Cursor = field(repr=False)
    checkpoint: Cursor = field(repr=False)
    scanned_through: Cursor | None = field(repr=False)
    snapshots: tuple[int, ...] = field(repr=False)
    # True only if persisted from the matching completed native witness.
    complete: bool = False

    def __post_init__(self) -> None:
        if (
            not _valid_id(self.run_id)
            or not _valid_id(self.dataset_id)
            or not isinstance(self.definition_digest, str)
            or not _DIGEST.fullmatch(self.definition_digest)
            or self.mode not in {"incremental", "merge"}
            or type(self.snapshots) is not tuple
            or len(self.snapshots) > 10_000
            or any(type(s) is not int or not 1 <= s < 2**63 for s in self.snapshots)
            or any(a >= b for a, b in zip(self.snapshots, self.snapshots[1:], strict=False))
            or type(self.complete) is not bool
        ):
            raise ProgressInvalid()
        before, current = _checked(self.before), _checked(self.checkpoint)
        if _comparison(current, before) < 0:
            raise ProgressInvalid()
        if not self.snapshots:
            if (
                self.scanned_through is not None
                or self.complete
                or _comparison(before, current) != 0
            ):
                raise ProgressInvalid()
        else:
            scanned = self.scanned_through
            if scanned is None or _comparison(_checked(scanned), current) > 0:
                raise ProgressInvalid()
            if self.mode == "incremental" and _comparison(scanned, current) != 0:
                raise ProgressInvalid()


@dataclass(frozen=True)
class ProgressDecision:
    action: Literal[
        "needs_empty_target_proof", "prior_run", "already_recorded", "record_native_commit"
    ]
    cursor: Cursor = field(repr=False)
    scanned_through: Cursor | None = field(repr=False)
    snapshot_id: int | None
    native_complete: bool
    # v1 snapshot metadata does not contain counts. Even a terminal native
    # witness isn't sufficient for an accurate metadata success writeback.
    counts_verified: Literal[False] = False


def reconcile_progress(
    durable: DurableRunCursor, witness: CommitWitness | None
) -> ProgressDecision:
    """Never step over an unrecorded chunk or infer successful external effects.

    The write protocol requires durable recording of chunk N before starting
    N+1. At most one committed snapshot may be ahead after a crash. A previous
    completed run can establish only its own checkpoint, not current success.
    No native witness for an empty run is not proof of an empty target.
    """
    if type(durable) is not DurableRunCursor:
        raise ProgressInvalid()
    if witness is None:
        if durable.snapshots:
            raise ProgressInvalid()
        return ProgressDecision("needs_empty_target_proof", durable.before, None, None, False)
    if (
        type(witness) is not CommitWitness
        or type(witness.snapshot_id) is not int
        or not 1 <= witness.snapshot_id < 2**63
    ):
        raise ProgressInvalid()
    commit = witness.commit
    if (
        commit.target_id != durable.dataset_id
        or commit.definition_digest != durable.definition_digest
        or commit.mode != durable.mode
        or commit.checkpoint.kind != durable.before.kind
        or commit.scanned_through.kind != durable.before.kind
    ):
        raise ProgressInvalid()
    if commit.run_id != durable.run_id:
        if (
            durable.snapshots
            or not commit.complete
            or _comparison(commit.checkpoint, durable.before) != 0
        ):
            raise ProgressInvalid()
        return ProgressDecision("prior_run", durable.before, None, witness.snapshot_id, False)
    if durable.snapshots and witness.snapshot_id == durable.snapshots[-1]:
        if (
            commit.chunk != len(durable.snapshots)
            or durable.scanned_through is None
            or _comparison(commit.checkpoint, durable.checkpoint) != 0
            or _comparison(commit.scanned_through, durable.scanned_through) != 0
            or commit.complete != durable.complete
        ):
            raise ProgressInvalid()
        return ProgressDecision(
            "already_recorded",
            durable.checkpoint,
            durable.scanned_through,
            witness.snapshot_id,
            durable.complete,
        )
    if (
        durable.complete
        or commit.chunk != len(durable.snapshots) + 1
        or (durable.snapshots and witness.snapshot_id <= durable.snapshots[-1])
        or _comparison(commit.checkpoint, durable.checkpoint) < 0
        or (
            durable.scanned_through is not None
            and _comparison(commit.scanned_through, durable.scanned_through) <= 0
        )
        or (
            durable.mode == "incremental"
            and _comparison(commit.scanned_through, durable.checkpoint) <= 0
        )
    ):
        raise ProgressInvalid()
    return ProgressDecision(
        "record_native_commit",
        commit.checkpoint,
        commit.scanned_through,
        witness.snapshot_id,
        commit.complete,
    )
