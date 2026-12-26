"""Reserved read-only quality aggregates of an actual current DuckLake snapshot.

No user SQL, remote source query, registry, persistence, or downstream release.
The caller must use the guarded read-only worker mount and finish its actual
post-use attestations/close before attempting the metadata terminal transaction.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import cast

import duckdb

from datafoundation.pipeline.quality_binding import NativeQualityBinding, PreparedQuality
from datafoundation.pipeline.quality_result import QualityInvalid, QualityResult, evaluate
from datafoundation.pipeline.sync_cursor import CursorKind
from datafoundation.pipeline.sync_witness import parse_commit

from .lake_sync_append import _INSERT_KEYS, _MERGE_KEYS, LakeTarget, _ident
from .lake_sync_full import FullCommit

_SYSTEM = {"_df_loaded_at": "TIMESTAMP WITH TIME ZONE", "_df_run_id": "UUID"}
_TIMEOUT_SECONDS = 120
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class NativeQualityResult:
    binding_digest: str
    snapshot_id: int
    source_digest: str
    result: QualityResult = field(repr=False)


def _native_identity(con: duckdb.DuckDBPyConnection, target: LakeTarget, pin: int) -> None:
    # The real connection must be the locked native read-only lake mount, not
    # merely a caller asserting the query is read-only.
    if (
        type(con) is not duckdb.DuckDBPyConnection
        or con.execute(
            "SELECT current_setting('lock_configuration'),current_setting('enable_external_access')"
        ).fetchone()
        != (True, False)
        or con.execute(
            "SELECT database_name,readonly FROM duckdb_databases() WHERE type='ducklake'"
        ).fetchall()
        != [("lake", True)]
        or con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
        != (pin,)
        or con.execute(
            "SELECT schema_name,table_name FROM duckdb_tables() "
            "WHERE database_name='lake' AND table_name=?",
            [target.name],
        ).fetchall()
        != [("raw", target.name)]
        or con.execute(
            "SELECT schema_id,table_id,table_uuid FROM ducklake_table_info('lake') "
            "WHERE table_name=?",
            [target.name],
        ).fetchall()
        != [(target.schema_id, target.table_id, target.table_uuid)]
    ):
        raise QualityInvalid()


def _witness(
    con: duckdb.DuckDBPyConnection, native: NativeQualityBinding, pin: int
) -> tuple[str, int | None]:
    target = native.target
    rows = con.execute(
        """SELECT author,commit_message,commit_extra_info,changes FROM ducklake_snapshots('lake')
           WHERE snapshot_id=?""",
        [pin],
    ).fetchall()
    if len(rows) != 1:
        raise QualityInvalid()
    author, message, payload, changes = rows[0]
    accepted = _INSERT_KEYS if native.mode == "incremental" else _MERGE_KEYS
    if (
        author != "datafoundation"
        or message != f"sync:{native.sync_id}"
        or not isinstance(payload, str)
        or not 1 <= len(payload) <= 2048
        or type(changes) is not dict
        or not changes
        or not set(changes) <= accepted
        or any(type(ids) is not list or ids != [str(target.table_id)] for ids in changes.values())
    ):
        raise QualityInvalid()
    data = json.loads(payload)
    if type(data) is not dict:
        raise QualityInvalid()
    total: int | None
    if native.mode == "full":
        commit = FullCommit(
            native.run_id,
            target.dataset_id,
            data["definition_digest"],
            data["previous_rows"],
            data["current_rows"],
        )
        if commit.payload() != payload:
            raise QualityInvalid()
        total = commit.current_rows
    else:
        cursor_kind = data["cursor_kind"]
        parsed = parse_commit(
            payload,
            target_id=target.dataset_id,
            definition_digest=data["definition_digest"],
            cursor_kind=cast(CursorKind, cursor_kind),
        )
        if parsed.run_id != native.run_id or parsed.mode != native.mode or not parsed.complete:
            raise QualityInvalid()
        total = None
    source_digest = hashlib.sha256(
        json.dumps(
            [
                str(target.tenant_id),
                str(target.dataset_id),
                target.name,
                target.schema_id,
                target.table_id,
                str(target.table_uuid),
                pin,
                str(native.sync_id),
                payload,
            ],
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
    ).hexdigest()
    return source_digest, total


def _read(con: duckdb.DuckDBPyConnection, prepared: PreparedQuality) -> NativeQualityResult:
    """Only an internally prepared fixed quality AST, never SQL from caller input."""
    binding = prepared.binding
    native = prepared.native
    ds = prepared.dataset
    plan = prepared.plan
    pin = binding.snapshot_id
    if (
        native is None
        or type(pin) is not int
        or not 1 <= pin < 2**63
        or native.target.tenant_id != binding.tenant_id
        or native.target.dataset_id != binding.dataset_id
        or native.target.name != ds.name
        or ds.space != "raw"
        or plan.query.datasets != (f"raw.{ds.name}",)
        or plan.query.max_rows != 1
        or any(plan.query.output_masks)
        or plan.query.visible_relations
    ):
        raise QualityInvalid()
    target = native.target
    # A current snapshot only. Historical identity mapping/expiry has not been
    # proved. A newer snapshot (even unrelated) conservatively refuses this read.
    _native_identity(con, target, pin)
    con.execute("BEGIN TRANSACTION")
    try:
        _native_identity(con, target, pin)
        source_digest, witness_total = _witness(con, native, pin)
        # Both names come from exact native/registered identity and fixed
        # identifier grammar. The integer snapshot is typed and bounded above.
        relation = f"lake.raw.{_ident(target.name)} AT (VERSION => {pin})"
        columns = con.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()  # noqa: S608
        actual = {row[0]: row[1] for row in columns}
        expected = {c.name: c.engine_type for c in ds.columns}
        if (
            not expected
            or len(expected) != len(ds.columns)
            or any(c.removed or c.physical != c.name for c in ds.columns)
            or len(actual) != len(columns)
            or any(actual.get(name) != typ for name, typ in expected.items())
            or any(_SYSTEM.get(name) != typ for name, typ in actual.items() if name not in expected)
        ):
            raise QualityInvalid()
        alias = "snap_" + binding.dataset_id.hex
        con.execute(
            f'CREATE TEMP VIEW "{alias}" AS SELECT * FROM {relation}'  # noqa: S608
        )
        # Exactly one complete aggregate row, not a sample. Query was built by
        # compile_quality/rewrite from the actual owner's current full-row ACL.
        result_cursor = con.execute(plan.query.sql, dict(plan.query.parameters))
        if [column[0] for column in result_cursor.description or ()] != ["violations", "total"]:
            raise QualityInvalid()
        rows = result_cursor.fetchmany(2)
        if len(rows) != 1 or len(rows[0]) != 2:
            raise QualityInvalid()
        result = evaluate(
            plan.kind, prepared.threshold, {"violations": rows[0][0], "total": rows[0][1]}
        )
        complete_count = con.execute(f'SELECT count(*) FROM temp.main."{alias}"').fetchone()  # noqa: S608
        if (
            result.status == "error"
            or result.total is None
            or complete_count != (result.total,)
            or (witness_total is not None and result.total != witness_total)
        ):
            raise QualityInvalid()
        _native_identity(con, target, pin)
        if _witness(con, native, pin) != (source_digest, witness_total):
            raise QualityInvalid()
        return NativeQualityResult(binding.digest, pin, source_digest, result)
    finally:
        # No durable DDL/DML even for the private temporary relation. Any
        # rollback failure makes it impossible to persist the aggregate.
        con.execute("ROLLBACK")


async def read_reserved_quality(
    con: duckdb.DuckDBPyConnection, prepared: PreparedQuality
) -> NativeQualityResult:
    """Bounded await; drain the actual native thread before mount/slot release."""
    task = asyncio.create_task(asyncio.to_thread(_read, con, prepared))
    interrupted = False
    cancelled_during_drain = False
    try:
        done, _ = await asyncio.wait({task}, timeout=_TIMEOUT_SECONDS)
        if done:
            try:
                return task.result()
            except Exception:
                raise QualityInvalid() from None
        interrupted = True
    except asyncio.CancelledError:
        interrupted = True
        raise
    finally:
        if interrupted:
            try:
                con.interrupt()
            except Exception:
                _LOG.warning("quality_native_interrupt_unconfirmed")
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled_during_drain = True
                    continue
                except Exception:
                    break
            # Consume native exceptions without exposing raw SQL or paths.
            if task.done() and not task.cancelled():
                task.exception()
            if cancelled_during_drain:
                raise asyncio.CancelledError()
    raise QualityInvalid()
