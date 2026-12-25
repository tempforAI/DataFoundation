"""Reserved, bounded incremental/merge native write and commit reconciliation.

Only a trusted holder of an already locked, one-use worker lake mount can use
this component.  It is not a source reader, job/authorization boundary, route,
or registry.  A caller must prove source generation, actual EOF, lease and
current authorization separately.  The native table identity must be persisted
from its original trusted creation, never inferred again after a mismatch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID

import duckdb

from datafoundation.pipeline.sync_cursor import (
    Cursor,
    CursorWindow,
    check_chunk,
    compare,
    parse_cursor,
    plan_window,
)
from datafoundation.pipeline.sync_definition import SyncDefinition
from datafoundation.pipeline.sync_witness import CommitWitness, SyncCommit, bind_snapshot

_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_DECIMAL = re.compile(r"DECIMAL\(([1-9]|[12][0-9]|3[0-8]),([0-9]|[12][0-9]|3[0-8])\)\Z")
_BITS = {"TINYINT": 8, "SMALLINT": 16, "INTEGER": 32, "BIGINT": 64}
_TYPES = frozenset({*_BITS, "VARCHAR", "BOOLEAN", "DATE", "TIME", "TIMESTAMP", "TIMESTAMPTZ"})
_INSERT_KEYS = {"inlined_insert", "tables_inserted_into"}
_MERGE_KEYS = _INSERT_KEYS | {"inlined_delete", "tables_deleted_from"}
_MAX_ROWS = 10_000
_MAX_CELLS = 100_000
_MAX_BYTES = 8 * 1024 * 1024
_MAX_CELL_BYTES = 64 * 1024


class LakeAppendInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("sync_schema_incompatible")


class LakeAppendUncertain(RuntimeError):
    """An outcome cannot be inferred; never automatically replay the write."""

    def __init__(self) -> None:
        super().__init__("sync_commit_unconfirmed")


def _id(value: object) -> UUID:
    if type(value) is not UUID or value.int == 0:
        raise LakeAppendInvalid()
    return value


def _name(value: object) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value) or value.startswith("df_"):
        raise LakeAppendInvalid()
    return value


def _ident(value: str) -> str:
    return f'"{_name(value)}"'


def _native_id(value: object) -> int:
    if type(value) is not int or not 1 <= value < 2**63:
        raise LakeAppendInvalid()
    return value


@dataclass(frozen=True)
class LakeTarget:
    tenant_id: UUID
    dataset_id: UUID
    name: str = field(repr=False)
    schema_id: int
    table_id: int
    table_uuid: UUID

    def __post_init__(self) -> None:
        _id(self.tenant_id)
        _id(self.dataset_id)
        _name(self.name)
        _native_id(self.schema_id)
        _native_id(self.table_id)
        _id(self.table_uuid)


def _locked_worker(con: duckdb.DuckDBPyConnection) -> None:
    if type(con) is not duckdb.DuckDBPyConnection:
        raise LakeAppendInvalid()
    if con.execute(
        "SELECT current_setting('lock_configuration'),current_setting('enable_external_access')"
    ).fetchone() != (True, False):
        raise LakeAppendInvalid()
    if con.execute(
        "SELECT readonly FROM duckdb_databases() WHERE database_name='lake'"
    ).fetchall() != [(False,)]:
        raise LakeAppendInvalid()


def capture_unique_raw_target(
    con: duckdb.DuckDBPyConnection, *, tenant_id: UUID, dataset_id: UUID, name: str
) -> LakeTarget:
    """Capture only immediately after trusted creation in the reserved proof.

    DuckLake 1.1 table_info has schema_id but no schema name. Native DuckDB
    table OIDs are NOT DuckLake table_id. In this narrow component accept only
    a globally unique table name that is also exactly one native raw relation.
    Equal names in a different namespace conservatively reject. Never use this
    routine to automatically rebind an existing persisted registration.
    """
    _locked_worker(con)
    _name(name)
    names = con.execute(
        "SELECT schema_name,table_name FROM duckdb_tables() "
        "WHERE database_name='lake' AND table_name=?",
        [name],
    ).fetchall()
    if names != [("raw", name)]:
        raise LakeAppendInvalid()
    rows = con.execute(
        "SELECT schema_id,table_id,table_uuid FROM ducklake_table_info('lake') WHERE table_name=?",
        [name],
    ).fetchall()
    if len(rows) != 1 or len(rows[0]) != 3:
        raise LakeAppendInvalid()
    schema, table, uid = rows[0]
    return LakeTarget(tenant_id, dataset_id, name, _native_id(schema), _native_id(table), _id(uid))


def _verify_binding(
    con: duckdb.DuckDBPyConnection, target: LakeTarget, definition: SyncDefinition
) -> None:
    if (
        type(target) is not LakeTarget
        or type(definition) is not SyncDefinition
        or definition.tenant_id != target.tenant_id
        or definition.target_name != target.name
        or definition.mode not in {"full", "incremental", "merge"}
        or (
            definition.mode == "full"
            and (definition.initial_window is not None or definition.cursor_source_id is not None)
        )
        or (
            definition.mode != "full"
            and (definition.initial_window is None or definition.cursor_source_id is None)
        )
    ):
        raise LakeAppendInvalid()
    if (
        capture_unique_raw_target(
            con, tenant_id=target.tenant_id, dataset_id=target.dataset_id, name=target.name
        )
        != target
    ):
        raise LakeAppendInvalid()
    cols = definition.columns
    if not 1 <= len(cols) <= 128 or len({c.target for c in cols}) != len(cols):
        raise LakeAppendInvalid()
    for col in cols:
        _name(col.target)
        _type(col.engine_type)
    expected = [(c.target, _native_type(c.engine_type)) for c in cols] + [
        ("_df_loaded_at", "TIMESTAMP WITH TIME ZONE"),
        ("_df_run_id", "UUID"),
    ]
    actual = con.execute(
        "SELECT column_name,data_type FROM duckdb_columns() WHERE database_name='lake' "
        "AND schema_name='raw' AND table_name=? ORDER BY column_index",
        [target.name],
    ).fetchall()
    if actual != expected:
        raise LakeAppendInvalid()


def _type(value: str) -> str:
    match = _DECIMAL.fullmatch(value)
    if value not in _TYPES and (match is None or int(match[2]) > int(match[1])):
        raise LakeAppendInvalid()
    return value


def _native_type(value: str) -> str:
    return "TIMESTAMP WITH TIME ZONE" if value == "TIMESTAMPTZ" else value


def _cell(value: object, dtype: str) -> int:
    """Reject narrowing/coercion and nonfinite/complex values before SQL."""
    _type(dtype)
    if value is None:
        return 1
    if dtype in _BITS:
        if type(value) is int and -(1 << (_BITS[dtype] - 1)) <= value < (1 << (_BITS[dtype] - 1)):
            return 8
    elif dtype == "VARCHAR" and type(value) is str and "\x00" not in value:
        try:
            size = len(value.encode("utf-8"))
        except UnicodeError:
            raise LakeAppendInvalid() from None
        if size <= _MAX_CELL_BYTES:
            return size
    elif dtype == "BOOLEAN" and type(value) is bool:
        return 1
    elif dtype == "DATE" and type(value) is date:
        return 8
    elif dtype == "TIME" and type(value) is time and value.tzinfo is None:
        return 8
    elif dtype in {"TIMESTAMP", "TIMESTAMPTZ"} and type(value) is datetime:
        if (value.utcoffset() is not None) == (dtype == "TIMESTAMPTZ"):
            return 16
    elif (
        (match := _DECIMAL.fullmatch(dtype)) is not None
        and type(value) is Decimal
        and value.is_finite()
    ):
        p, scale = int(match[1]), int(match[2])
        parts = value.as_tuple()
        exponent = parts.exponent
        if (
            type(exponent) is int
            and exponent >= -scale
            and max(0, len(parts.digits) + exponent) <= p - scale
        ):
            return 24
    raise LakeAppendInvalid()


def _checked_rows(
    definition: SyncDefinition,
    window: CursorWindow,
    rows: tuple[tuple[object, ...], ...],
    *,
    next_value: Cursor | None,
    eof: bool,
) -> tuple[Cursor | None, Cursor]:
    base = definition.initial_window
    if (
        base is None
        or window.mode != definition.mode
        or window.checkpoint.kind != base.checkpoint.kind
        or not 1 <= definition.chunk_rows
        or len(rows) > min(_MAX_ROWS, definition.chunk_rows)
        or len(rows) > definition.max_rows_per_run
        or len(rows) * len(definition.columns) > _MAX_CELLS
        or type(rows) is not tuple
    ):
        raise LakeAppendInvalid()
    positions = [
        i for i, c in enumerate(definition.columns) if c.source_id == definition.cursor_source_id
    ]
    if len(positions) != 1:
        raise LakeAppendInvalid()
    pos = positions[0]
    values: list[Cursor] = []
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
        value = row[pos]
        raw = value.isoformat() if isinstance(value, date) else value
        values.append(parse_cursor(window.checkpoint.kind, raw))
    checked = check_chunk(
        window, values, next_value=next_value, eof=eof, chunk_limit=definition.chunk_rows
    )
    return checked.scanned_through, checked.cursor


def _witness(
    row: tuple[Any, ...], target: LakeTarget, definition: SyncDefinition, sync_id: UUID
) -> CommitWitness:
    if len(row) != 5 or definition.initial_window is None:
        raise LakeAppendInvalid()
    sid, author, message, payload, changes = row
    if (
        type(changes) is not dict
        or not changes
        or not set(changes) <= (_INSERT_KEYS if definition.mode == "incremental" else _MERGE_KEYS)
        or any(type(ids) is not list or ids != [str(target.table_id)] for ids in changes.values())
    ):
        raise LakeAppendInvalid()
    result = bind_snapshot(
        snapshot_id=sid,
        author=author,
        message=message,
        payload=payload,
        sync_id=sync_id,
        target_id=target.dataset_id,
        definition_digest=definition.digest(),
        cursor_kind=definition.initial_window.checkpoint.kind,
    )
    if result.commit.mode != definition.mode:
        raise LakeAppendInvalid()
    return result


_COLUMNS = "snapshot_id,author,commit_message,commit_extra_info,changes"


def _latest_witness(
    con: duckdb.DuckDBPyConnection, target: LakeTarget, definition: SyncDefinition, sync_id: UUID
) -> CommitWitness | None:
    """Read a real newest matching native snapshot; never fall back after a mismatch."""
    _verify_binding(con, target, definition)
    _id(sync_id)
    row = con.execute(
        f"SELECT {_COLUMNS} FROM ducklake_snapshots('lake') WHERE commit_message=? "  # noqa: S608
        "ORDER BY snapshot_id DESC LIMIT 1",
        [f"sync:{sync_id}"],
    ).fetchone()
    return None if row is None else _witness(row, target, definition, sync_id)


def _continue(
    con: duckdb.DuckDBPyConnection,
    target: LakeTarget,
    definition: SyncDefinition,
    window: CursorWindow,
    sync_id: UUID,
    run_id: UUID,
    chunk: int,
) -> None:
    prior = _latest_witness(con, target, definition, sync_id)
    if prior is None:
        initial = definition.initial_window
        if initial is None or chunk != 1 or window != initial:
            raise LakeAppendInvalid()
        # The initial reserved append only starts with a truly empty target.
        if (
            con.execute(f"SELECT 1 FROM lake.raw.{_ident(target.name)} LIMIT 1").fetchone()  # noqa: S608
            is not None
        ):
            raise LakeAppendInvalid()
        return
    # This first implementation conservatively refuses intervening snapshots,
    # even unrelated-table events, rather than guessing an unverified target
    # history. Future per-target history/lease binding can lift this restriction.
    newest = con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
    if newest != (prior.snapshot_id,) or compare(prior.commit.checkpoint, window.checkpoint) != 0:
        raise LakeAppendInvalid()
    initial = definition.initial_window
    if initial is None or definition.mode not in {"incremental", "merge"}:
        raise LakeAppendInvalid()
    if prior.commit.complete:
        expected = plan_window(
            definition.mode,
            initial.checkpoint.kind,
            initial=initial.checkpoint.encoded(),
            previous=prior.commit.checkpoint.encoded(),
            lookback=definition.lookback,
        )
        if prior.commit.run_id == run_id or chunk != 1 or window != expected:
            raise LakeAppendInvalid()
    else:
        expected = CursorWindow(
            definition.mode, prior.commit.checkpoint, prior.commit.scanned_through, True
        )
        # Incremental uses the same strict boundary whether marked a continued
        # group or a freshly planned identical high-water window.
        if definition.mode == "incremental":
            expected = CursorWindow(
                definition.mode,
                prior.commit.checkpoint,
                prior.commit.scanned_through,
                window.after_group,
            )
        if prior.commit.run_id != run_id or chunk != prior.commit.chunk + 1 or window != expected:
            raise LakeAppendInvalid()


def _write_reserved_chunk(
    con: duckdb.DuckDBPyConnection,
    target: LakeTarget,
    definition: SyncDefinition,
    window: CursorWindow,
    rows: tuple[tuple[object, ...], ...],
    *,
    sync_id: UUID,
    run_id: UUID,
    chunk: int,
    next_value: Cursor | None,
    eof: bool,
) -> CommitWitness | None:
    """One actual transaction, bound values and a real native commit witness.

    No-op EOF returns no snapshot; a future durable worker records the proven
    no-op separately. This reserved component is synchronous: future callers
    must retain the worker lease and budget until actual native completion.
    """
    _id(sync_id)
    _id(run_id)
    if type(chunk) is not int or not 1 <= chunk < 2**31:
        raise LakeAppendInvalid()
    _verify_binding(con, target, definition)
    scanned, checkpoint = _checked_rows(definition, window, rows, next_value=next_value, eof=eof)
    con.execute("BEGIN")
    started_commit = False
    try:
        _verify_binding(con, target, definition)
        _continue(con, target, definition, window, sync_id, run_id, chunk)
        if scanned is None:
            con.execute("ROLLBACK")
            return None
        if definition.mode not in {"incremental", "merge"}:
            raise LakeAppendInvalid()
        commit = SyncCommit(
            run_id,
            target.dataset_id,
            definition.digest(),
            definition.mode,
            checkpoint,
            scanned,
            chunk,
            eof,
        )
        if definition.mode == "merge":
            if not _merge_groups(con, target, definition, rows, run_id):
                con.execute("ROLLBACK")
                return None
        else:
            _append_groups(con, target, definition, rows, run_id)
        con.execute(
            "CALL lake.set_commit_message(?, ?, extra_info => ?)",
            ["datafoundation", f"sync:{sync_id}", commit.payload()],
        )
        started_commit = True
        con.execute("COMMIT")
        last = con.execute("FROM lake.last_committed_snapshot()").fetchone()
        if last is None or len(last) != 1:
            raise LakeAppendUncertain()
        actual = con.execute(
            f"SELECT {_COLUMNS} FROM ducklake_snapshots('lake') WHERE snapshot_id=?",  # noqa: S608
            [last[0]],
        ).fetchone()
        if (
            actual is None
            or (witness := _witness(actual, target, definition, sync_id)).commit != commit
        ):
            raise LakeAppendUncertain()
        return witness
    except BaseException as exc:
        if started_commit:
            # A COMMIT failure can be ambiguous. Even successful rollback of a
            # later transaction is not proof this earlier commit didn't happen.
            raise LakeAppendUncertain() from None
        try:
            con.execute("ROLLBACK")
        except BaseException:
            raise LakeAppendUncertain() from None
        if isinstance(exc, (LakeAppendInvalid, ValueError)):
            raise LakeAppendInvalid() from None
        # Never expose a native message containing source values or paths.
        raise LakeAppendInvalid() from None


def _append_groups(
    con: duckdb.DuckDBPyConnection,
    target: LakeTarget,
    definition: SyncDefinition,
    rows: tuple[tuple[object, ...], ...],
    run_id: UUID,
) -> None:
    names = ", ".join(_ident(c.target) for c in definition.columns)
    params = ", ".join(f"CAST(? AS {_type(c.engine_type)})" for c in definition.columns)
    # Actual driver-bound parameters only. Statement shape and identifiers
    # derive from a checked definition and verified raw native target.
    # Limit each statement and parameter vector; one transaction for the
    # entire reserved chunk. A later failure rolls back all earlier groups.
    prefix = (
        f'INSERT INTO lake.raw.{_ident(target.name)} ({names}, "_df_loaded_at", "_df_run_id") '  # noqa: S608
        "VALUES "
    )
    value_shape = f"({params}, CURRENT_TIMESTAMP, CAST(? AS UUID))"
    group_size = min(256, max(1, 4096 // (len(definition.columns) + 1)))
    for start in range(0, len(rows), group_size):
        group = rows[start : start + group_size]
        sql = prefix + ",".join(value_shape for _ in group)
        bound = [value for row in group for value in (*row, run_id)]
        con.execute(sql, bound)


def _merge_rows(
    definition: SyncDefinition,
    rows: tuple[tuple[object, ...], ...],
    window: CursorWindow,
) -> tuple[tuple[object, ...], ...]:
    """Initial single integer business-key subset; reject ambiguous same-key ties."""
    if len(definition.primary_key) != 1:
        raise LakeAppendInvalid()
    keys = [i for i, c in enumerate(definition.columns) if c.target == definition.primary_key[0]]
    cursors = [
        i for i, c in enumerate(definition.columns) if c.source_id == definition.cursor_source_id
    ]
    if len(keys) != 1 or len(cursors) != 1 or definition.columns[keys[0]].engine_type not in _BITS:
        raise LakeAppendInvalid()
    key_pos, cursor_pos = keys[0], cursors[0]
    selected: dict[int, tuple[Cursor, tuple[object, ...]]] = {}
    for row in rows:
        key = row[key_pos]
        if type(key) is not int:
            raise LakeAppendInvalid()
        value = row[cursor_pos]
        raw = value.isoformat() if isinstance(value, date) else value
        cursor = parse_cursor(window.checkpoint.kind, raw)
        old = selected.get(key)
        if old is not None:
            order = compare(cursor, old[0])
            if order == 0:
                raise LakeAppendInvalid()
            if order < 0:
                continue
        selected[key] = (cursor, row)
    return tuple(row for _, row in selected.values())


def _merge_groups(
    con: duckdb.DuckDBPyConnection,
    target: LakeTarget,
    definition: SyncDefinition,
    rows: tuple[tuple[object, ...], ...],
    run_id: UUID,
) -> bool:
    """Bounded actual native MERGE with only private already checked rows and identifiers.

    No delete-detection, arbitrary filters or key types. Current target keys
    must be unique/non-null. Lookback may not overwrite a newer target cursor.
    If no row can change, do not pretend a native snapshot exists; durable
    no-op/scan completion remains a future worker responsibility.
    """
    window = definition.initial_window
    if window is None:
        raise LakeAppendInvalid()
    rows = _merge_rows(definition, rows, window)
    key = _ident(definition.primary_key[0])
    cursor = _ident(
        next(c.target for c in definition.columns if c.source_id == definition.cursor_source_id)
    )
    relation = f"lake.raw.{_ident(target.name)}"
    count = con.execute(f"SELECT count(*) FROM {relation}").fetchone()  # noqa: S608
    if count is None or len(count) != 1 or type(count[0]) is not int or count[0] > 100_000:
        raise LakeAppendInvalid()
    if (
        con.execute(
            f"SELECT 1 FROM {relation} WHERE {key} IS NULL OR {cursor} IS NULL LIMIT 1"  # noqa: S608
        ).fetchone()
        is not None
    ):  # noqa: S608
        raise LakeAppendInvalid()
    if (
        con.execute(
            f"SELECT 1 FROM {relation} GROUP BY {key} HAVING count(*) > 1 LIMIT 1"  # noqa: S608
        ).fetchone()
        is not None
    ):  # noqa: S608
        raise LakeAppendInvalid()
    names = [_ident(c.target) for c in definition.columns] + ['"_df_loaded_at"', '"_df_run_id"']
    params = ", ".join(f"CAST(? AS {_type(c.engine_type)})" for c in definition.columns)
    value_shape = f"({params}, CURRENT_TIMESTAMP, CAST(? AS UUID))"
    aliases = ", ".join(names)
    assignments = ", ".join(f"{name}=s.{name}" for name in names if name != key)
    group_size = min(256, max(1, 4096 // (len(definition.columns) + 1)))
    changed = False
    for start in range(0, len(rows), group_size):
        group = rows[start : start + group_size]
        values = ",".join(value_shape for _ in group)
        source = f"(VALUES {values}) AS s({aliases})"
        bound = [value for row in group for value in (*row, run_id)]
        # Real target existence and comparison determine whether this group can
        # change data. Never claim all-stale input created a new snapshot.
        eligible = con.execute(
            f"SELECT 1 FROM {source} LEFT JOIN {relation} t ON t.{key}=s.{key} "  # noqa: S608
            f"WHERE t.{key} IS NULL OR s.{cursor}>=t.{cursor} LIMIT 1",
            bound,
        ).fetchone()
        if eligible is None:
            continue
        con.execute(
            f"MERGE INTO {relation} t USING {source} ON t.{key}=s.{key} "  # noqa: S608
            f"WHEN MATCHED AND s.{cursor}>=t.{cursor} THEN UPDATE SET {assignments} "
            f"WHEN NOT MATCHED THEN INSERT ({aliases}) "
            f"VALUES ({', '.join(f's.{name}' for name in names)})",
            bound,
        )
        changed = True
    return changed


def latest_append_witness(
    con: duckdb.DuckDBPyConnection, target: LakeTarget, definition: SyncDefinition, sync_id: UUID
) -> CommitWitness | None:
    if definition.mode != "incremental":
        raise LakeAppendInvalid()
    return _latest_witness(con, target, definition, sync_id)


def latest_merge_witness(
    con: duckdb.DuckDBPyConnection, target: LakeTarget, definition: SyncDefinition, sync_id: UUID
) -> CommitWitness | None:
    if definition.mode != "merge":
        raise LakeAppendInvalid()
    return _latest_witness(con, target, definition, sync_id)


def append_reserved_chunk(
    con: duckdb.DuckDBPyConnection,
    target: LakeTarget,
    definition: SyncDefinition,
    window: CursorWindow,
    rows: tuple[tuple[object, ...], ...],
    *,
    sync_id: UUID,
    run_id: UUID,
    chunk: int,
    next_value: Cursor | None,
    eof: bool,
) -> CommitWitness | None:
    if definition.mode != "incremental":
        raise LakeAppendInvalid()
    return _write_reserved_chunk(
        con,
        target,
        definition,
        window,
        rows,
        sync_id=sync_id,
        run_id=run_id,
        chunk=chunk,
        next_value=next_value,
        eof=eof,
    )


def merge_reserved_chunk(
    con: duckdb.DuckDBPyConnection,
    target: LakeTarget,
    definition: SyncDefinition,
    window: CursorWindow,
    rows: tuple[tuple[object, ...], ...],
    *,
    sync_id: UUID,
    run_id: UUID,
    chunk: int,
    next_value: Cursor | None,
    eof: bool,
) -> CommitWitness | None:
    if definition.mode != "merge":
        raise LakeAppendInvalid()
    return _write_reserved_chunk(
        con,
        target,
        definition,
        window,
        rows,
        sync_id=sync_id,
        run_id=run_id,
        chunk=chunk,
        next_value=next_value,
        eof=eof,
    )
