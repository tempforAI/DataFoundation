"""Pure metadata protocol; no simulated claim of an actual snapshot commit."""

import json
from typing import Any
from uuid import UUID

import pytest

from datafoundation.pipeline.sync_cursor import parse_cursor
from datafoundation.pipeline.sync_witness import (
    SyncCommit,
    WitnessInvalid,
    bind_snapshot,
    parse_commit,
)

SYNC = UUID(int=1)
RUN = UUID(int=2)
TARGET = UUID(int=3)
DIGEST = "a" * 64


def sample(*, complete: bool = False) -> SyncCommit:
    return SyncCommit(
        RUN,
        TARGET,
        DIGEST,
        "merge",
        parse_cursor("integer", 20),
        parse_cursor("integer", 15),
        1,
        complete,
    )


def decode(raw: object) -> SyncCommit:
    return parse_commit(raw, target_id=TARGET, definition_digest=DIGEST, cursor_kind="integer")


def test_partial_chunk_is_distinct_from_completed_run() -> None:
    first = sample()
    assert decode(first.payload()) == first
    assert decode(first.payload()).complete is False
    last = sample(complete=True)
    witness = bind_snapshot(
        snapshot_id=13,
        author="datafoundation",
        message=f"sync:{SYNC}",
        payload=last.payload(),
        sync_id=SYNC,
        target_id=TARGET,
        definition_digest=DIGEST,
        cursor_kind="integer",
    )
    assert witness.snapshot_id == 13 and witness.commit.complete is True
    assert witness.commit.checkpoint.encoded() == "20"
    assert witness.commit.scanned_through.encoded() == "15"


@pytest.mark.parametrize(
    "changes",
    [
        {"complete": 1},
        {"chunk": True},
        {"v": True},
        {"v": 2},
        {"kind": "model"},
        {"target_id": str(UUID(int=4))},
        {"definition_digest": "b" * 64},
        {"cursor": "01"},
        {"cursor": 20},
        {"cursor_kind": "timestamp"},
        {"scanned_through": "21"},
        {"mode": "incremental"},
        {"run_id": "0" * 36},
        {"unknown": False},
    ],
)
def test_reject_wrong_metadata(changes: dict[str, Any]) -> None:
    payload = json.loads(sample().payload())
    payload.update(changes)
    with pytest.raises(WitnessInvalid, match="^sync_cursor_invalid$"):
        decode(json.dumps(payload))


def test_ambiguous_legacy_or_duplicate_keys_cannot_establish_completion() -> None:
    for raw in [
        json.dumps({"run_id": str(RUN), "kind": "sync", "cursor": "20"}),
        sample().payload().replace('"complete":false', '"complete":true,"complete":false'),
        "[" * 1024 + "]" * 1024,
        " " * 2049,
    ]:
        with pytest.raises(WitnessInvalid):
            decode(raw)


@pytest.mark.parametrize(
    ("author", "message", "snap"),
    [
        ("other", f"sync:{SYNC}", 1),
        ("datafoundation", f"sync:{RUN}", 1),
        ("datafoundation", f"sync:{SYNC}", 0),
        ("datafoundation", f"sync:{SYNC}", True),
    ],
)
def test_only_intended_snapshot_identity(author: str, message: str, snap: int) -> None:
    with pytest.raises(WitnessInvalid):
        bind_snapshot(
            snapshot_id=snap,
            author=author,
            message=message,
            payload=sample().payload(),
            sync_id=SYNC,
            target_id=TARGET,
            definition_digest=DIGEST,
            cursor_kind="integer",
        )
