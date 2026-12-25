"""Reserved native full replacement: all bounded rows or the previous version.

No source/authorization/lease proof, registry or user SQL. Requires the already
locked, verified worker lake connection and the original persisted native target
identity. No automatic rebinding or retry after an uncertain native commit.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from uuid import UUID

import duckdb

from datafoundation.pipeline.sync_definition import SyncDefinition

from .lake_sync_append import (
    _COLUMNS,
    _MAX_BYTES,
    _MAX_CELLS,
    _MAX_ROWS,
    _MERGE_KEYS,
    LakeAppendInvalid,
    LakeAppendUncertain,
    LakeTarget,
    _append_groups,
    _cell,
    _id,
    _ident,
    _verify_binding,
)


@dataclass(frozen=True)
class FullCommit:
    run_id: UUID
    target_id: UUID
    definition_digest: str = field(repr=False)
    previous_rows: int
    current_rows: int

    def __post_init__(self) -> None:
        _id(self.run_id)
        _id(self.target_id)
        if (
            type(self.previous_rows) is not int
            or not 0 <= self.previous_rows <= 100_000
            or type(self.current_rows) is not int
            or not 0 <= self.current_rows <= _MAX_ROWS
            or not isinstance(self.definition_digest, str)
            or len(self.definition_digest) != 64
            or any(c not in "0123456789abcdef" for c in self.definition_digest)
        ):
            raise LakeAppendInvalid()

    def payload(self) -> str:
        return json.dumps(
            {
                "v": 1,
                "kind": "sync",
                "mode": "full",
                "complete": True,
                "cursor": None,
                "chunk": 1,
                "run_id": str(self.run_id),
                "target_id": str(self.target_id),
                "definition_digest": self.definition_digest,
                "previous_rows": self.previous_rows,
                "current_rows": self.current_rows,
            },
            sort_keys=True,
            separators=(",", ":"),
        )


@dataclass(frozen=True)
class FullWitness:
    snapshot_id: int
    commit: FullCommit


def _pairs(items: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for name, value in items:
        if name in out:
            raise LakeAppendInvalid()
        out[name] = value
    return out


def _parse_full(payload: object, target: LakeTarget, definition: SyncDefinition) -> FullCommit:
    if not isinstance(payload, str) or not 1 <= len(payload) <= 2048 or not payload.isascii():
        raise LakeAppendInvalid()
    try:
        value = json.loads(payload, object_pairs_hook=_pairs)
        if type(value) is not dict or set(value) != {
            "v",
            "kind",
            "mode",
            "complete",
            "cursor",
            "chunk",
            "run_id",
            "target_id",
            "definition_digest",
            "previous_rows",
            "current_rows",
        }:
            raise LakeAppendInvalid()
        run_id = UUID(value["run_id"])
        commit = FullCommit(
            run_id,
            target.dataset_id,
            definition.digest(),
            value["previous_rows"],
            value["current_rows"],
        )
        # Canonical equality enforces exact version/types/identity and rejects
        # float/bool aliases, duplicate/unknown fields and noncanonical UUID.
        if commit.payload() != payload:
            raise LakeAppendInvalid()
        return commit
    except (TypeError, ValueError, OverflowError, RecursionError, AttributeError):
        raise LakeAppendInvalid() from None


def _witness(
    row: tuple[object, ...], target: LakeTarget, definition: SyncDefinition, sync_id: UUID
) -> FullWitness:
    if len(row) != 5:
        raise LakeAppendInvalid()
    sid, author, message, payload, changes = row
    if (
        type(sid) is not int
        or not 1 <= sid < 2**63
        or author != "datafoundation"
        or message != f"sync:{sync_id}"
        or type(changes) is not dict
        or not changes
        or not set(changes) <= _MERGE_KEYS
        or any(type(ids) is not list or ids != [str(target.table_id)] for ids in changes.values())
    ):
        raise LakeAppendInvalid()
    return FullWitness(sid, _parse_full(payload, target, definition))


def latest_full_witness(
    con: duckdb.DuckDBPyConnection, target: LakeTarget, definition: SyncDefinition, sync_id: UUID
) -> FullWitness | None:
    if definition.mode != "full":
        raise LakeAppendInvalid()
    _id(sync_id)
    _verify_binding(con, target, definition)
    row = con.execute(
        f"SELECT {_COLUMNS} FROM ducklake_snapshots('lake') "  # noqa: S608
        "WHERE commit_message=? ORDER BY snapshot_id DESC LIMIT 1",
        [f"sync:{sync_id}"],
    ).fetchone()
    return None if row is None else _witness(row, target, definition, sync_id)


def _count(con: duckdb.DuckDBPyConnection, target: LakeTarget) -> int:
    row = con.execute(f"SELECT count(*) FROM lake.raw.{_ident(target.name)}").fetchone()  # noqa: S608
    if row is None or len(row) != 1 or type(row[0]) is not int or not 0 <= row[0] <= 100_000:
        raise LakeAppendInvalid()
    return row[0]


def replace_reserved_full(
    con: duckdb.DuckDBPyConnection,
    target: LakeTarget,
    definition: SyncDefinition,
    rows: tuple[tuple[object, ...], ...],
    *,
    sync_id: UUID,
    run_id: UUID,
    eof: bool,
) -> FullWitness | None:
    """Prove actual native transaction and snapshot counts for complete bounded input.

    EOF is a trusted caller obligation, not user-supplied; the reserved native
    primitive cannot itself authorize/establish complete original source reads.
    Empty-source/empty-target returns no snapshot; no fabricated completion.
    """
    _id(sync_id)
    _id(run_id)
    if (
        definition.mode != "full"
        or eof is not True
        or type(rows) is not tuple
        or len(rows) > min(_MAX_ROWS, definition.max_rows_per_run)
        or len(rows) * len(definition.columns) > _MAX_CELLS
    ):
        raise LakeAppendInvalid()
    _verify_binding(con, target, definition)
    total = 0
    for row in rows:
        if type(row) is not tuple or len(row) != len(definition.columns):
            raise LakeAppendInvalid()
        total += sum(
            _cell(value, col.engine_type)
            for value, col in zip(row, definition.columns, strict=True)
        )
        if total > _MAX_BYTES:
            raise LakeAppendInvalid()
    # Primary-key enforcement for this first narrow full implementation is
    # deferred. Refuse rather than pretend DuckLake has unique constraints.
    if definition.primary_key:
        raise LakeAppendInvalid()
    con.execute("BEGIN")
    commit_started = False
    try:
        _verify_binding(con, target, definition)
        current = _count(con, target)
        prior = latest_full_witness(con, target, definition, sync_id)
        if prior is None:
            if current:
                raise LakeAppendInvalid()
        else:
            if (
                prior.commit.run_id == run_id
                or prior.commit.current_rows != current
                or con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
                != (prior.snapshot_id,)
            ):
                raise LakeAppendInvalid()
        if not rows and not current:
            con.execute("ROLLBACK")
            return None
        con.execute(f"DELETE FROM lake.raw.{_ident(target.name)}")  # noqa: S608
        _append_groups(con, target, definition, rows, run_id)
        if _count(con, target) != len(rows):
            raise LakeAppendInvalid()
        commit = FullCommit(run_id, target.dataset_id, definition.digest(), current, len(rows))
        con.execute(
            "CALL lake.set_commit_message(?, ?, extra_info => ?)",
            ["datafoundation", f"sync:{sync_id}", commit.payload()],
        )
        commit_started = True
        con.execute("COMMIT")
        last = con.execute("FROM lake.last_committed_snapshot()").fetchone()
        witness = latest_full_witness(con, target, definition, sync_id)
        if witness is None or witness.commit != commit or last != (witness.snapshot_id,):
            raise LakeAppendUncertain()
        return witness
    except BaseException:
        if commit_started:
            raise LakeAppendUncertain() from None
        try:
            con.execute("ROLLBACK")
        except BaseException:
            raise LakeAppendUncertain() from None
        raise LakeAppendInvalid() from None
