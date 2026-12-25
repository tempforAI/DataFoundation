"""Deterministic crash-reconciliation invariants; no native effect is simulated as a job success."""

from dataclasses import replace
from uuid import UUID

import pytest

from datafoundation.pipeline.sync_cursor import Cursor, CursorMode, parse_cursor
from datafoundation.pipeline.sync_progress import (
    DurableRunCursor,
    ProgressInvalid,
    reconcile_progress,
)
from datafoundation.pipeline.sync_witness import CommitWitness, SyncCommit

RUN, TARGET, OLD = (UUID(int=i) for i in (1, 2, 3))
DIGEST = "a" * 64


def cursor(n: int) -> Cursor:
    return parse_cursor("integer", n)


def durable(*, mode: CursorMode = "incremental") -> DurableRunCursor:
    return DurableRunCursor(RUN, TARGET, DIGEST, mode, cursor(10), cursor(10), None, ())


def witness(
    chunk: int,
    value: int,
    *,
    snapshot: int = 100,
    complete: bool = False,
    run: UUID = RUN,
    mode: CursorMode = "incremental",
    through: int | None = None,
) -> CommitWitness:
    return CommitWitness(
        snapshot,
        SyncCommit(
            run,
            TARGET,
            DIGEST,
            mode,
            cursor(value),
            cursor(value if through is None else through),
            chunk,
            complete,
        ),
    )


def test_missing_commit_never_says_empty_or_succeeded() -> None:
    current = durable()
    missing = reconcile_progress(current, None)
    assert missing.action == "needs_empty_target_proof" and not missing.native_complete
    prior = reconcile_progress(current, witness(5, 10, run=OLD, complete=True))
    assert prior.action == "prior_run" and not prior.native_complete
    recovered = reconcile_progress(current, witness(1, 12))
    assert recovered.action == "record_native_commit" and recovered.cursor == cursor(12)
    assert not recovered.native_complete and not recovered.counts_verified
    with pytest.raises(ProgressInvalid):
        reconcile_progress(current, witness(2, 12))


def test_one_advanced_commit_only_and_completed_replay_is_readback() -> None:
    current = replace(
        durable(), checkpoint=cursor(12), scanned_through=cursor(12), snapshots=(100,)
    )
    same = reconcile_progress(current, witness(1, 12))
    assert same.action == "already_recorded"
    next_result = reconcile_progress(current, witness(2, 20, snapshot=102, complete=True))
    assert next_result.action == "record_native_commit" and next_result.native_complete
    assert not next_result.counts_verified
    for wrong in (
        None,
        witness(1, 11),
        witness(2, 11, snapshot=101),
        witness(3, 20, snapshot=102),
        witness(2, 20, snapshot=99),
        witness(2, 20, run=OLD),
    ):
        with pytest.raises(ProgressInvalid):
            reconcile_progress(current, wrong)
    terminal = replace(
        current,
        checkpoint=cursor(20),
        scanned_through=cursor(20),
        snapshots=(100, 102),
        complete=True,
    )
    readback = reconcile_progress(terminal, witness(2, 20, snapshot=102, complete=True))
    assert readback.action == "already_recorded" and readback.native_complete
    with pytest.raises(ProgressInvalid):
        reconcile_progress(terminal, witness(3, 21, snapshot=103))


def test_merge_recovery_preserves_scan_and_highwater_separately() -> None:
    current = durable(mode="merge")
    old_change = reconcile_progress(current, witness(1, 10, mode="merge", through=5))
    assert old_change.cursor == cursor(10) and old_change.scanned_through == cursor(5)
    advanced = replace(current, scanned_through=cursor(5), snapshots=(100,))
    next_old = reconcile_progress(advanced, witness(2, 10, mode="merge", through=6, snapshot=101))
    assert next_old.cursor == cursor(10) and next_old.scanned_through == cursor(6)
    with pytest.raises(ProgressInvalid):
        reconcile_progress(advanced, witness(2, 10, mode="merge", through=5, snapshot=101))
