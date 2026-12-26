"""First full materialization on a reserved, locked native worker.

This creates a previously absent raw table and its complete bounded contents
in one native transaction. It is not an authorized job or dataset publisher.
A trusted durable reservation, actual complete source read, active lake
admission and current authorization remain required outside this component.
An uncertain or unpublished table is never automatically adopted or deleted.
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import Event
from uuid import UUID

import duckdb

from datafoundation.pipeline.sync_definition import SyncDefinition

from .lake_sync_append import (
    _COLUMNS,
    _INSERT_KEYS,
    _MAX_BYTES,
    _MAX_CELLS,
    _MAX_ROWS,
    LakeAppendInvalid,
    LakeAppendUncertain,
    LakeTarget,
    _cell,
    _id,
    _ident,
    _locked_worker,
    _type,
    _verify_binding,
    capture_unique_raw_target,
)
from .lake_sync_full import FullCommit


@dataclass(frozen=True)
class InitialFullWitness:
    target: LakeTarget
    snapshot_id: int
    commit: FullCommit


def _absent(con: duckdb.DuckDBPyConnection, name: str) -> None:
    if con.execute(
        "SELECT schema_name FROM duckdb_schemas() WHERE database_name='lake' AND schema_name='raw'"
    ).fetchall() != [("raw",)]:
        raise LakeAppendInvalid()
    for relation in ("duckdb_tables()", "duckdb_views()"):
        # Relation is one of two private fixed metadata functions.
        if (
            con.execute(
                f"SELECT 1 FROM {relation} WHERE database_name='lake' "  # noqa: S608
                "AND "
                + ("table_name" if relation == "duckdb_tables()" else "view_name")
                + "=? LIMIT 1",
                [name],
            ).fetchone()
            is not None
        ):
            raise LakeAppendInvalid()


def _check_cancel(cancel: Event | None) -> None:
    # Only a private, trusted owner may supply this cooperative signal.
    if cancel is not None and (type(cancel) is not Event or cancel.is_set()):
        raise LakeAppendInvalid()


def _insert(
    con: duckdb.DuckDBPyConnection,
    definition: SyncDefinition,
    rows: tuple[tuple[object, ...], ...],
    run_id: UUID,
    cancel: Event | None,
) -> None:
    names = ", ".join(_ident(c.target) for c in definition.columns)
    params = ", ".join(f"CAST(? AS {_type(c.engine_type)})" for c in definition.columns)
    prefix = (
        f"INSERT INTO lake.raw.{_ident(definition.target_name)} "  # noqa: S608
        f'({names}, "_df_loaded_at", "_df_run_id") VALUES '
    )
    shape = f"({params}, CURRENT_TIMESTAMP, CAST(? AS UUID))"
    size = min(256, max(1, 4096 // (len(definition.columns) + 1)))
    for start in range(0, len(rows), size):
        _check_cancel(cancel)
        group = rows[start : start + size]
        con.execute(
            prefix + ",".join(shape for _ in group),
            [value for row in group for value in (*row, run_id)],
        )
        _check_cancel(cancel)


def create_initial_full(
    con: duckdb.DuckDBPyConnection,
    definition: SyncDefinition,
    rows: tuple[tuple[object, ...], ...],
    *,
    dataset_id: UUID,
    sync_id: UUID,
    run_id: UUID,
    eof: bool,
    cancel: Event | None = None,
) -> InitialFullWitness:
    """Return actual original native identity and observed committed snapshot.

    The initial snapshot includes the table's creation, even for zero rows.
    A normal subsequent full-run witness must not be inferred from this
    differently identified creation snapshot. No existing same-name relation
    is ever rebound, replaced, truncated or reclaimed. The optional private
    signal stops before commit at bounded cooperative points. Once COMMIT
    is attempted, do not infer rollback from cancellation: retain actual
    witness verification or report an uncertain native effect.
    """
    _check_cancel(cancel)
    _locked_worker(con)
    _id(dataset_id)
    _id(sync_id)
    _id(run_id)
    if (
        type(definition) is not SyncDefinition
        or definition.mode != "full"
        or definition.primary_key
        or definition.initial_window is not None
        or definition.cursor_source_id is not None
        or eof is not True
        or type(rows) is not tuple
        or not 1 <= len(definition.columns) <= 128
        or len(rows) > min(_MAX_ROWS, definition.max_rows_per_run)
        or len(rows) * len(definition.columns) > _MAX_CELLS
        or len({c.target for c in definition.columns}) != len(definition.columns)
    ):
        raise LakeAppendInvalid()
    _id(definition.tenant_id)
    name = _ident(definition.target_name)
    definitions = ", ".join(
        f"{_ident(c.target)} {_type(c.engine_type)}" for c in definition.columns
    )
    total = 0
    for row in rows:
        _check_cancel(cancel)
        if type(row) is not tuple or len(row) != len(definition.columns):
            raise LakeAppendInvalid()
        total += sum(
            _cell(value, col.engine_type)
            for value, col in zip(row, definition.columns, strict=True)
        )
        if total > _MAX_BYTES:
            raise LakeAppendInvalid()

    # The actual raw namespace must already exist. Creation only, no IF NOT EXISTS.
    message = f"sync-init:{sync_id}"
    try:
        _absent(con, definition.target_name)
    except BaseException:
        # No native mutation or transaction was attempted.
        raise LakeAppendInvalid() from None
    commit = FullCommit(run_id, dataset_id, definition.digest(), 0, len(rows))
    _check_cancel(cancel)
    try:
        con.execute("BEGIN")
    except BaseException:
        # An interrupted BEGIN need not have returned its actual state.
        # Only the real owning connection's subsequent close proves cleanup.
        raise LakeAppendUncertain() from None
    started = False
    try:
        _check_cancel(cancel)
        _absent(con, definition.target_name)
        if (
            con.execute(
                "SELECT 1 FROM ducklake_snapshots('lake') WHERE commit_message=? LIMIT 1",
                [message],
            ).fetchone()
            is not None
        ):
            raise LakeAppendInvalid()
        _check_cancel(cancel)
        con.execute(
            f'CREATE TABLE lake.raw.{name} ({definitions}, "_df_loaded_at" TIMESTAMPTZ, '  # noqa: S608
            '"_df_run_id" UUID)'
        )
        _check_cancel(cancel)
        _insert(con, definition, rows, run_id, cancel)
        _check_cancel(cancel)
        if con.execute(f"SELECT count(*) FROM lake.raw.{name}").fetchone() != (len(rows),):  # noqa: S608
            raise LakeAppendInvalid()
        _check_cancel(cancel)
        con.execute(
            "CALL lake.set_commit_message(?, ?, extra_info => ?)",
            ["datafoundation", message, commit.payload()],
        )
        _check_cancel(cancel)
        started = True
        con.execute("COMMIT")
        last = con.execute("FROM lake.last_committed_snapshot()").fetchone()
        target = capture_unique_raw_target(
            con,
            tenant_id=definition.tenant_id,
            dataset_id=dataset_id,
            name=definition.target_name,
        )
        _verify_binding(con, target, definition)
        observations = con.execute(
            f"SELECT {_COLUMNS} FROM ducklake_snapshots('lake') "  # noqa: S608
            "WHERE commit_message=? ORDER BY snapshot_id DESC LIMIT 2",
            [message],
        ).fetchall()
        if len(observations) != 1:
            raise LakeAppendUncertain()
        sid, author, actual_message, payload, changes = observations[0]
        if (
            type(sid) is not int
            or not 1 <= sid < 2**63
            or last != (sid,)
            or con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
            != (sid,)
            or author != "datafoundation"
            or actual_message != message
            or payload != commit.payload()
            or type(changes) is not dict
            or changes.get("tables_created") != [f"raw.{definition.target_name}"]
            or not set(changes) <= {"tables_created", *_INSERT_KEYS}
            or bool(set(changes) & _INSERT_KEYS) != bool(rows)
            or any(changes[key] != [str(target.table_id)] for key in set(changes) & _INSERT_KEYS)
            or con.execute(f"SELECT count(*) FROM lake.raw.{name}").fetchone() != (len(rows),)  # noqa: S608
        ):
            raise LakeAppendUncertain()
        return InitialFullWitness(target, sid, commit)
    except BaseException:
        if started:
            raise LakeAppendUncertain() from None
        try:
            con.execute("ROLLBACK")
        except BaseException:
            raise LakeAppendUncertain() from None
        raise LakeAppendInvalid() from None
