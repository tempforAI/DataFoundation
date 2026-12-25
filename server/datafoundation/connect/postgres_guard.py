"""Hold a real source lock and bind every native source statement to exact identity.

No caller-provided SQL, identifiers, credential or source endpoint. Source SQL
has one relation occurrence, with a materialized identity assertion on its
actual row type even if the table is empty. The user gateway references only
the trusted local view; the native scanner still uses the fixed pinned source.
"""

from __future__ import annotations

import asyncio
import math
import os
import shutil
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

import asyncpg

from datafoundation.config import Settings
from datafoundation.store import Database

from . import postgres_tls
from .egress import pin_target
from .native_identity import DB_IDENTITY_SQL, MAX_OID, RelationIdentity, read_database_identity
from .postgres import _SIGNATURES, _SYSTEM, _close, _deny_internal_database, _ensure_closed
from .postgres_attach import (
    _COLUMNS,
    _IDENTITY,
    _TABLE,
    AttachUnavailable,
    PreparedPostgres,
    _binding,
    _ident,
    _identity,
    _lit,
    _table_identity,
    prepare_postgres,
    verify_prepared_current,
)
from .source_slots import SOURCE_SLOTS, SourceBusy, SourceCloseUnconfirmed, SourceLease

_RELTYPE = """SELECT c.reltype::bigint FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname=$1 AND c.relname=$2 AND c.oid::bigint=$3 AND c.relkind='r'"""
_LOCKED = """SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_locks
 WHERE pid=pg_catalog.pg_backend_pid() AND locktype='relation'
 AND relation::bigint=$1 AND mode='AccessShareLock' AND granted)"""
_GUARD_COLUMN = "__df_guard_relation_oid"
_GUARD_ROWS = "__df_guard_rows"
_GUARD_BYTES = "__df_guard_bytes"
_MAX_ROWS = 100_000
_MAX_CELL = 1024 * 1024
_MAX_BYTES = 64 * 1024 * 1024


def guarded_relation(dataset: UUID) -> tuple[str, str, str]:
    if not isinstance(dataset, UUID):
        raise AttachUnavailable()
    return "memory", "main", f"df_pg_{dataset.hex}"


def source_fallback_ms(prepared: PreparedPostgres) -> int:
    effective = prepared.effective_timeout_ms
    if type(effective) is not int or not 1 <= effective <= min(30, prepared.binding.timeout) * 1000:
        raise AttachUnavailable()
    return effective + 5000


def _effective_ms(prepared: PreparedPostgres, timeout_s: float | None) -> int:
    if timeout_s is None:
        timeout_s = min(30, prepared.binding.timeout)
    if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise AttachUnavailable()
    result = int(min(30, prepared.binding.timeout, timeout_s) * 1000)
    if result < 1:
        raise AttachUnavailable()
    return result


def _statement(prepared: PreparedPostgres, rowtype: int) -> str:
    b = prepared.binding
    fallback_ms = source_fallback_ms(prepared)
    if (
        type(rowtype) is not int
        or not 1 <= rowtype <= MAX_OID
        or b.native_identity.relation.relation_oid != prepared.table_oid
        or not b.columns
        or len({c.name.lower() for c in b.columns}) != len(b.columns)
        or any(c.name.lower() in {_GUARD_COLUMN, _GUARD_ROWS, _GUARD_BYTES} for c in b.columns)
    ):
        raise AttachUnavailable()
    columns = ",".join(_ident(c.name) for c in b.columns)
    selected = ",".join("t." + _ident(c.name) for c in b.columns)
    # Count logical uncompressed value bytes, not TOAST's stored size. Fixed
    # overhead per column/row conservatively accounts for scanner framing.
    lengths = [
        "COALESCE(pg_catalog.octet_length(t."
        + _ident(c.name)
        + ("" if c.native_type in {"text", "character varying", "character"} else "::text")
        + "),0)::bigint"
        for c in b.columns
    ]
    cell_guard = " AND ".join(f"({length})<={_MAX_CELL}" for length in lengths)
    row_bytes = " + ".join([str(32 + 16 * len(lengths)), *lengths])
    table = ".".join(_ident(x) for x in (b.config.schemas[0], b.table))
    database = b.native_identity.relation.database
    tls_check = (
        "AND EXISTS(SELECT 1 FROM pg_catalog.pg_stat_ssl WHERE pid=pg_catalog.pg_backend_pid() "
        "AND ssl AND version IN ('TLSv1.2','TLSv1.3'))"
        if b.config.sslmode == "verify-full"
        else ""
    )
    signatures = ",".join(map(_lit, _SIGNATURES))
    systems = ",".join(map(_lit, _SYSTEM))
    # The LEFT JOIN returns an identity-bearing sentinel even for a truly
    # empty table. `pg_typeof(t.*)` binds to the actual parsed row type (not
    # another lookup of a mutable name). A materialized CTE forces the source
    # assertion before filtering only the empty sentinel, even for aggregates.
    return f"""WITH checked AS MATERIALIZED (
      SELECT {columns},{_GUARD_COLUMN} FROM (
      SELECT {selected},t.tableoid::bigint AS {_GUARD_COLUMN},
        pg_catalog.row_number() OVER df_scan AS {_GUARD_ROWS},
        pg_catalog.sum({row_bytes}) OVER df_scan AS {_GUARD_BYTES}
      FROM (VALUES (1)) guard(dummy) LEFT JOIN ONLY {table} AS t ON true
      WHERE 1/(CASE WHEN pg_catalog.pg_typeof(t.*)::oid::bigint={rowtype}
        AND (t.tableoid IS NULL OR t.tableoid::bigint={prepared.table_oid})
        AND (SELECT system_identifier FROM ({DB_IDENTITY_SQL}) df_identity
             WHERE database_oid={database.database_oid})={_lit(database.system_identifier)}
        AND pg_catalog.current_database()={_lit(b.config.database)}
        AND current_user={_lit(b.config.username)}
        AND pg_catalog.inet_server_addr()={_lit(str(prepared.target.ip))}::pg_catalog.inet
        AND pg_catalog.inet_server_port()={prepared.target.port}
        AND pg_catalog.current_setting('transaction_read_only')='on'
        {tls_check}
        AND pg_catalog.current_setting('server_version_num')::integer={prepared.identity.version}
        AND (SELECT setting::integer FROM pg_catalog.pg_settings
            WHERE name='statement_timeout' AND unit='ms')={fallback_ms}
        AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname NOT IN ({systems})
            AND (c.relname IN ({signatures}) OR
                (n.nspname='df' AND c.relname='df_schema_migrations')))
        THEN 1 ELSE 0 END)=1
        AND CASE WHEN {cell_guard} THEN true ELSE
           ('df_source_resource_limit_' || COALESCE(t.tableoid::text,'0'))::integer=1 END
      WINDOW df_scan AS (ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
      LIMIT {_MAX_ROWS + 1}
      ) df_checked
      WHERE CASE WHEN {_GUARD_ROWS}<={_MAX_ROWS} AND {_GUARD_BYTES}<={_MAX_BYTES}
        THEN true ELSE ('df_source_resource_limit_' || {_GUARD_ROWS}::text)::integer=1 END
    ), verified AS MATERIALIZED (SELECT pg_catalog.count(*) AS n FROM checked)
    SELECT {columns} FROM verified CROSS JOIN checked
    WHERE verified.n>=1 AND {_GUARD_COLUMN} IS NOT NULL"""  # noqa: S608


class SourceGuard:
    """Actual pinned source connection/readonly transaction, owned by one slot."""

    def __init__(
        self, conn: Any, transaction: Any, rowtype: int, lease: SourceLease | None = None
    ) -> None:
        self._conn, self._transaction = conn, transaction
        self._lease = lease
        self._ca_dir: Path | None = None
        self._pid = os.getpid()
        self._rowtype = rowtype
        self._closed = threading.Event()

    @property
    def closed(self) -> bool:
        if os.getpid() != self._pid:
            raise AttachUnavailable()
        return self._closed.is_set()

    def native_rootcert(self, prepared: PreparedPostgres) -> str:
        if (
            self.closed
            or prepared.guard is not self
            or prepared.binding.config.sslmode != "verify-full"
        ):
            raise AttachUnavailable()
        pem = prepared.binding.config.sslrootcert_pem
        if pem is None:
            return "system"
        if self._ca_dir is None:
            raise AttachUnavailable()
        return str(self._ca_dir / "root.pem")

    def configure_ca(self, pem: str | None) -> None:
        if pem is None:
            return
        directory = Path(tempfile.mkdtemp(prefix="df-pg-ca-", dir="/tmp"))
        self._ca_dir = directory
        try:
            fd = os.open(
                directory / "root.pem", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(fd, "wb") as stream:
                stream.write(pem.encode("utf-8"))
        except BaseException:
            self.discard_ca()
            raise

    def discard_ca(self) -> None:
        if self._ca_dir is not None:
            shutil.rmtree(self._ca_dir)
            self._ca_dir = None

    def statement(self, prepared: PreparedPostgres) -> str:
        # Read only immutable inputs on the native factory worker thread.
        if self.closed or prepared.guard is not self:
            raise AttachUnavailable()
        return _statement(prepared, self._rowtype)

    async def verify(self, prepared: PreparedPostgres) -> None:
        try:
            if self.closed or prepared.guard is not self or self._conn.is_closed():
                raise AttachUnavailable()
            if await _verified(self._conn, prepared) != self._rowtype:
                raise AttachUnavailable()
        except Exception:
            raise AttachUnavailable() from None

    async def close(self) -> None:
        if self.closed:
            return
        try:
            if not self._conn.is_closed():
                await self._transaction.rollback()
        finally:
            try:
                await _close(self._conn)
            finally:
                if self._conn.is_closed():
                    self.discard_ca()
                    self._closed.set()
                    if self._lease is not None:
                        self._lease.release()
        if not self.closed:
            raise AttachUnavailable()


async def _verified(conn: Any, prepared: PreparedPostgres) -> int:
    b, target = prepared.binding, prepared.target
    if (
        b.config.sslmode == "verify-full"
        and await conn.fetchval(
            "SELECT ssl AND version IN ('TLSv1.2','TLSv1.3') FROM pg_catalog.pg_stat_ssl "
            "WHERE pid=pg_catalog.pg_backend_pid()"
        )
        is not True
    ):
        raise AttachUnavailable()
    if _identity(await conn.fetchrow(_IDENTITY), b, target) != prepared.identity:
        raise AttachUnavailable()
    await _deny_internal_database(conn)
    schema = b.config.schemas[0]
    relation = await conn.fetchrow(_TABLE.format(schema="$1", table="$2"), schema, b.table)
    columns = await conn.fetch(_COLUMNS.format(schema="$1", table="$2"), schema, b.table)
    oid = _table_identity(relation, columns, b.columns)
    actual = RelationIdentity.parse(await read_database_identity(conn), oid)
    if (
        actual is None
        or actual.bind(b.version) != b.native_identity
        or oid != prepared.table_oid
        or not await conn.fetchval(_LOCKED, oid)
    ):
        raise AttachUnavailable()
    rowtype = await conn.fetchval(_RELTYPE, schema, b.table, oid)
    if type(rowtype) is not int or not 1 <= rowtype <= MAX_OID:
        raise AttachUnavailable()
    return rowtype


async def prepare_guarded(
    db: Database,
    settings: Settings,
    tenant: UUID,
    source: UUID,
    version: int,
    dataset: UUID,
    *,
    timeout_s: float | None = None,
) -> PreparedPostgres:
    """Prepare actual identity and a second, independent held source lock."""
    prepared: PreparedPostgres | None = None
    lease: SourceLease | None = None
    conn: Any = None
    guard: SourceGuard | None = None
    try:
        # Reserve both possible live connections before any DNS or source I/O.
        initial, _, _ = await _binding(db, settings, tenant, source, version, dataset)
        if initial.concurrency < 2 or not postgres_tls.federated_tls_supported(initial.config):
            raise AttachUnavailable()
        lease = await SOURCE_SLOTS.acquire(tenant, source, initial.concurrency, weight=2)
        # Waiting cannot authorize a changed source or a newly reduced cap.
        prepared = await prepare_postgres(
            db, settings, tenant, source, version, dataset, expected_binding=initial
        )
        prepared = replace(prepared, effective_timeout_ms=_effective_ms(prepared, timeout_s))
        b = prepared.binding
        if b.concurrency < 2:
            raise AttachUnavailable()
        current, password, _ = await _binding(
            db, settings, tenant, source, version, dataset, credential=True
        )
        if current != b or password is None:
            raise AttachUnavailable()
        if await pin_target(b.policy, b.config.host, b.config.port) != prepared.target:
            raise AttachUnavailable()
        async with asyncio.timeout(15):
            if b.config.sslmode == "verify-full":
                conn = await postgres_tls.connect_verify_full(
                    b.config,
                    prepared.target,
                    password,
                    statement_timeout=5,
                    server_settings={
                        "default_transaction_read_only": "on",
                        "statement_timeout": "5000",
                        "lock_timeout": "5000",
                        "idle_in_transaction_session_timeout": "60000",
                        "search_path": "pg_catalog",
                    },
                )
            else:
                conn = await asyncpg.connect(
                    host=str(prepared.target.ip),
                    port=prepared.target.port,
                    database=b.config.database,
                    user=b.config.username,
                    password=password.reveal(),
                    ssl=False,
                    timeout=b.config.connect_timeout_seconds,
                    command_timeout=5,
                    server_settings={
                        "default_transaction_read_only": "on",
                        "statement_timeout": "5000",
                        "lock_timeout": "5000",
                        "idle_in_transaction_session_timeout": "60000",
                        "search_path": "pg_catalog",
                    },
                )
            tr = conn.transaction(readonly=True)
            await tr.start()
            table = ".".join(_ident(x) for x in (b.config.schemas[0], b.table))
            await conn.execute(f"LOCK TABLE ONLY {table} IN ACCESS SHARE MODE")  # noqa: S608
            rowtype = await _verified(conn, prepared)
            guard = SourceGuard(conn, tr, rowtype, lease)
            if b.config.sslmode == "verify-full":
                guard.configure_ca(b.config.sslrootcert_pem)
            guarded = replace(prepared, guard=guard)
            guard.statement(guarded)
            await verify_prepared_current(db, settings, guarded)
            return guarded
    except BaseException as exc:
        if prepared is not None:
            prepared.discard()
        # Unknown preflight/guard closure quarantines both reserved weights.
        releasable = not isinstance(exc, SourceCloseUnconfirmed)
        try:
            if conn is not None:
                try:
                    await _close(conn)
                finally:
                    _ensure_closed(conn)
        except SourceCloseUnconfirmed:
            releasable = False
        finally:
            if releasable and guard is not None:
                guard.discard_ca()
            if lease is not None and releasable:
                lease.release()
        if isinstance(exc, SourceBusy) or not isinstance(exc, Exception):
            raise
        raise AttachUnavailable() from None


async def verify_guarded_current(
    db: Database, settings: Settings, prepared: PreparedPostgres
) -> None:
    try:
        guard = prepared.guard
        if guard is None:
            raise AttachUnavailable()
        await verify_prepared_current(db, settings, prepared)
        b = prepared.binding
        if await pin_target(b.policy, b.config.host, b.config.port) != prepared.target:
            raise AttachUnavailable()
        await guard.verify(prepared)
    except Exception:
        raise AttachUnavailable() from None
