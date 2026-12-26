"""Versioned incremental/merge commit metadata (08 §4.5 and §6.5–6.6).

A chunk may advance a scan position without completing a run.  Never infer
success from a legacy, unversioned run_id/cursor pair.  The future native lake
reader must prove the actual target's snapshot and immutable definition before
using this metadata, and a transactional worker must recheck lease/authorization.
No commit, query, transport, data/credential read or registry is performed here.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from datafoundation.pipeline.sync_cursor import Cursor, CursorKind, compare, parse_cursor

_MAX_METADATA = 2048
_MAX_SNAPSHOT = 2**63 - 1
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class WitnessInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("sync_cursor_invalid")


@dataclass(frozen=True)
class SyncCommit:
    run_id: UUID
    target_id: UUID
    definition_digest: str = field(repr=False)
    mode: Literal["incremental", "merge"]
    checkpoint: Cursor = field(repr=False)
    scanned_through: Cursor = field(repr=False)
    chunk: int
    complete: bool

    def __post_init__(self) -> None:
        if (
            type(self.run_id) is not UUID
            or self.run_id.int == 0
            or type(self.target_id) is not UUID
            or self.target_id.int == 0
            or not isinstance(self.definition_digest, str)
            or not _HEX_DIGEST.fullmatch(self.definition_digest)
            or self.mode not in ("incremental", "merge")
            or type(self.chunk) is not int
            or not 1 <= self.chunk <= 2**31 - 1
            or type(self.complete) is not bool
            or compare(self.checkpoint, self.scanned_through) < 0
            or (self.mode == "incremental" and compare(self.checkpoint, self.scanned_through) != 0)
        ):
            raise WitnessInvalid()

    def payload(self) -> str:
        # The established run_id/kind/cursor fields remain.  The additive
        # versioned fields remove partial-run ambiguity and bind the definition
        # and target.  Only fixed typed data is emitted, never row values/SQL.
        result = json.dumps(
            {
                "v": 1,
                "kind": "sync",
                "run_id": str(self.run_id),
                "target_id": str(self.target_id),
                "definition_digest": self.definition_digest,
                "mode": self.mode,
                "cursor_kind": self.checkpoint.kind,
                "cursor": self.checkpoint.encoded(),
                "scanned_through": self.scanned_through.encoded(),
                "chunk": self.chunk,
                "complete": self.complete,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        if len(result) > _MAX_METADATA:
            raise WitnessInvalid()
        return result


def _pairs(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise WitnessInvalid()
        result[key] = value
    return result


def _nonfinite(_: str) -> object:
    raise WitnessInvalid()


def _uuid(raw: object) -> UUID:
    try:
        if not isinstance(raw, str) or len(raw) != 36:
            raise WitnessInvalid()
        result = UUID(raw)
        if result.int == 0 or str(result) != raw:
            raise WitnessInvalid()
        return result
    except ValueError:
        raise WitnessInvalid() from None


_KEYS = frozenset(
    {
        "v",
        "kind",
        "run_id",
        "target_id",
        "definition_digest",
        "mode",
        "cursor_kind",
        "cursor",
        "scanned_through",
        "chunk",
        "complete",
    }
)


def parse_commit(
    payload: object,
    *,
    target_id: UUID,
    definition_digest: str,
    cursor_kind: CursorKind,
) -> SyncCommit:
    """Strictly decode internal metadata for an already authorized target."""
    if (
        not isinstance(payload, str)
        or not 1 <= len(payload) <= _MAX_METADATA
        or not payload.isascii()
    ):
        raise WitnessInvalid()
    try:
        raw = json.loads(payload, object_pairs_hook=_pairs, parse_constant=_nonfinite)
        if (
            type(raw) is not dict
            or set(raw) != _KEYS
            or type(raw["v"]) is not int
            or raw["v"] != 1
            or raw["kind"] != "sync"
            or _uuid(raw["target_id"]) != target_id
            or raw["definition_digest"] != definition_digest
            or raw["cursor_kind"] != cursor_kind
            or type(raw["chunk"]) is not int
            or type(raw["complete"]) is not bool
            or not isinstance(raw["cursor"], str)
            or not isinstance(raw["scanned_through"], str)
        ):
            raise WitnessInvalid()
        mode: Literal["incremental", "merge"]
        if raw["mode"] == "incremental":
            mode = "incremental"
        elif raw["mode"] == "merge":
            mode = "merge"
        else:
            raise WitnessInvalid()
        commit = SyncCommit(
            _uuid(raw["run_id"]),
            target_id,
            definition_digest,
            mode,
            parse_cursor(cursor_kind, raw["cursor"]),
            parse_cursor(cursor_kind, raw["scanned_through"]),
            raw["chunk"],
            raw["complete"],
        )
        # Writers use lossless canonical strings. No alternate encodings may
        # silently establish a different persisted checkpoint.
        if (
            commit.checkpoint.encoded() != raw["cursor"]
            or commit.scanned_through.encoded() != raw["scanned_through"]
        ):
            raise WitnessInvalid()
        return commit
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise WitnessInvalid() from None


@dataclass(frozen=True)
class CommitWitness:
    snapshot_id: int
    commit: SyncCommit


def bind_snapshot(
    *,
    snapshot_id: int,
    author: str,
    message: str,
    payload: object,
    sync_id: UUID,
    target_id: UUID,
    definition_digest: str,
    cursor_kind: CursorKind,
) -> CommitWitness:
    """Check the actual target snapshot row provided by the future lake reader.

    A payload is not a database witness on its own.  The caller must read an
    authoritative snapshot bound to the actual dataset (not an arbitrary name)
    and must not fall back to older metadata after a matching row is invalid.
    """
    if (
        type(snapshot_id) is not int
        or not 1 <= snapshot_id <= _MAX_SNAPSHOT
        or type(sync_id) is not UUID
        or sync_id.int == 0
        or author != "datafoundation"
        or message != f"sync:{sync_id}"
    ):
        raise WitnessInvalid()
    return CommitWitness(
        snapshot_id,
        parse_commit(
            payload,
            target_id=target_id,
            definition_digest=definition_digest,
            cursor_kind=cursor_kind,
        ),
    )
