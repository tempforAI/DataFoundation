"""Read-only native re-attestation of a reserved initial full commit.

This supplies actual snapshot time, table identity, row count and physical
file bytes for a future metadata publication transaction. It neither
publishes nor supplies the cross-process writer/maintenance lock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import duckdb

from datafoundation.pipeline.sync_definition import SyncDefinition

from .lake_sync_append import (
    _INSERT_KEYS,
    LakeAppendInvalid,
    LakeAppendUncertain,
    _id,
    _ident,
    _native_type,
)
from .lake_sync_initial import InitialFullWitness


@dataclass(frozen=True)
class VerifiedInitialSnapshot:
    witness: InitialFullWitness
    snapshot_time: datetime
    rows: int
    file_count: int
    file_bytes: int


def _current(
    con: duckdb.DuckDBPyConnection, witness: InitialFullWitness, definition: SyncDefinition
) -> None:
    target = witness.target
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
        != (witness.snapshot_id,)
        or con.execute(
            "SELECT schema_name,table_name FROM duckdb_tables() WHERE database_name='lake' "
            "AND table_name=?",
            [target.name],
        ).fetchall()
        != [("raw", target.name)]
        or con.execute(
            "SELECT schema_id,table_id,table_uuid FROM ducklake_table_info('lake') "
            "WHERE table_name=?",
            [target.name],
        ).fetchall()
        != [(target.schema_id, target.table_id, target.table_uuid)]
        or con.execute(
            "SELECT column_name,data_type FROM duckdb_columns() WHERE database_name='lake' "
            "AND schema_name='raw' AND table_name=? ORDER BY column_index",
            [target.name],
        ).fetchall()
        != [
            *((col.target, _native_type(col.engine_type)) for col in definition.columns),
            ("_df_loaded_at", "TIMESTAMP WITH TIME ZONE"),
            ("_df_run_id", "UUID"),
        ]
    ):
        raise LakeAppendUncertain()


def verify_initial_snapshot(
    con: duckdb.DuckDBPyConnection,
    witness: InitialFullWitness,
    definition: SyncDefinition,
    *,
    sync_id: UUID,
) -> VerifiedInitialSnapshot:
    """Accept only the original exact creation witness and current real pin."""
    _id(sync_id)
    if (
        type(witness) is not InitialFullWitness
        or type(definition) is not SyncDefinition
        or definition.mode != "full"
        or witness.target.name != definition.target_name
        or witness.target.tenant_id != definition.tenant_id
        or witness.commit.target_id != witness.target.dataset_id
        or witness.commit.definition_digest != definition.digest()
        or witness.commit.previous_rows != 0
        or type(witness.snapshot_id) is not int
        or not 1 <= witness.snapshot_id < 2**63
    ):
        raise LakeAppendInvalid()
    target = witness.target
    message = f"sync-init:{sync_id}"
    try:
        _current(con, witness, definition)
        snapshots = con.execute(
            """SELECT snapshot_time,author,commit_extra_info,changes,snapshot_id
               FROM ducklake_snapshots('lake') WHERE commit_message=? LIMIT 2""",
            [message],
        ).fetchall()
        if len(snapshots) != 1:
            raise LakeAppendUncertain()
        stamp, author, payload, changes, sid = snapshots[0]
        files = con.execute(
            """SELECT file_count,file_size_bytes,delete_file_count,delete_file_size_bytes
               FROM ducklake_table_info('lake') WHERE table_name=?""",
            [target.name],
        ).fetchall()
        count = con.execute(
            f"""SELECT count(*), count(*) FILTER
                  (WHERE _df_run_id=? AND _df_loaded_at IS NOT NULL)
                FROM lake.raw.{_ident(target.name)}""",  # noqa: S608
            [witness.commit.run_id],
        ).fetchone()
        rows = witness.commit.current_rows
        if (
            type(stamp) is not datetime
            or stamp.utcoffset() is None
            or sid != witness.snapshot_id
            or author != "datafoundation"
            or payload != witness.commit.payload()
            or type(changes) is not dict
            or changes.get("tables_created") != [f"raw.{target.name}"]
            or not set(changes) <= {"tables_created", *_INSERT_KEYS}
            or bool(set(changes) & _INSERT_KEYS) != bool(rows)
            or any(changes[k] != [str(target.table_id)] for k in set(changes) & _INSERT_KEYS)
            or count != (rows, rows)
            or len(files) != 1
            or len(files[0]) != 4
            or any(type(n) is not int or not 0 <= n < 2**63 for n in files[0])
            or files[0][2:] != (0, 0)
        ):
            raise LakeAppendUncertain()
        file_count, file_bytes, _, _ = files[0]
        _current(con, witness, definition)
        return VerifiedInitialSnapshot(witness, stamp.astimezone(UTC), rows, file_count, file_bytes)
    except (duckdb.Error, ValueError, TypeError, OverflowError):
        raise LakeAppendUncertain() from None
