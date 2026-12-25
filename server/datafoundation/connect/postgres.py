"""Pinned-IP PostgreSQL connectivity and bounded read-only catalog discovery.

No DSN interpolations or arbitrary SQL. All connection parameters are typed.
DNS names requiring original-host TLS verification fail closed until the driver
can preserve SNI while dialing the pinned address.
"""

from __future__ import annotations

import asyncio
import ssl
import time
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase
from typing import Any

import asyncpg

from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.config import Secret

from . import postgres_tls
from .egress import EgressDenied, EgressPolicy, pin_target
from .native_identity import RelationIdentity, read_database_identity
from .source import PostgresConfig
from .source_slots import SourceCloseUnconfirmed

_SIGNATURES = ("ext_installations", "agent_turns", "record_history")
_SYSTEM = ("pg_catalog", "information_schema", "pg_toast")


class ProbeFailure(Exception):
    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    category: str
    warnings: tuple[str, ...]
    server_version: str
    latency_ms: int
    checked_at: datetime


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    ordinal: int
    native_type: str
    logical_type: str
    nullable: bool
    comment: str = ""


@dataclass(frozen=True)
class TableInfo:
    schema: str
    name: str
    kind: str
    columns: tuple[ColumnInfo, ...]
    primary_key: tuple[str, ...] = ()
    comment: str = ""
    row_estimate: int | None = None
    bytes_estimate: int | None = None
    native_identity: RelationIdentity | None = None


@dataclass(frozen=True)
class Discovery:
    tables: tuple[TableInfo, ...]
    truncated: bool


def _tls(config: PostgresConfig, host: str, ip: str) -> ssl.SSLContext | bool:
    if config.sslmode == "disable":
        return False
    # Never silently retry plaintext for allow/prefer; use certificate validation.
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if config.sslrootcert_pem:
        context.load_verify_locations(cadata=config.sslrootcert_pem)
    if config.sslmode == "verify-full":
        if host != ip:
            raise ProbeFailure("tls_failed")
        context.check_hostname = True
    else:
        # Chain validation remains mandatory. verify-ca/require do not specify
        # host identity, unlike verify-full. DNS is pinned by the egress layer.
        context.check_hostname = False
    return context


async def _connect(
    config: PostgresConfig, password: Secret, policy: EgressPolicy, *, statement_timeout: int
) -> Any:
    target = await pin_target(policy, config.host, config.port)
    if policy.mode == "saas" and config.sslmode in ("disable", "allow", "prefer"):
        raise ProbeFailure("tls_failed")
    if config.sslmode == "verify-full":
        try:
            return await postgres_tls.connect_verify_full(
                config,
                target,
                password,
                statement_timeout=statement_timeout,
                server_settings={
                    "default_transaction_read_only": "on",
                    "statement_timeout": str(statement_timeout * 1000),
                    "search_path": "pg_catalog",
                },
            )
        except postgres_tls.TLSUnavailable:
            raise ProbeFailure("tls_failed") from None
    tls = _tls(config, target.host, str(target.ip))
    try:
        return await asyncpg.connect(
            host=str(target.ip),
            port=target.port,
            database=config.database,
            user=config.username,
            password=password.reveal(),
            ssl=tls,
            timeout=config.connect_timeout_seconds,
            command_timeout=statement_timeout,
            server_settings={
                "default_transaction_read_only": "on",
                "statement_timeout": str(statement_timeout * 1000),
                "search_path": "pg_catalog",
            },
        )
    except TimeoutError:
        raise ProbeFailure("connect_timeout") from None


async def _close(conn: Any) -> None:
    try:
        await conn.close(timeout=1)
    except asyncio.CancelledError:
        conn.terminate()
        raise
    except Exception:
        conn.terminate()


def _ensure_closed(conn: Any) -> None:
    # Actual asyncpg connections expose synchronous transport state. An
    # absent, failing or false observation cannot refund a source lease.
    try:
        if conn.is_closed() is True:
            return
    except Exception:
        raise SourceCloseUnconfirmed("source connection closure unconfirmed") from None
    raise SourceCloseUnconfirmed("source connection closure unconfirmed")


async def _close_confirmed(conn: Any) -> None:
    try:
        await _close(conn)
    finally:
        _ensure_closed(conn)


async def _deny_internal_database(conn: Any) -> None:
    # Inspect only names and migration signatures, never business table rows.
    if await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname <> ALL($1::text[])
        AND (c.relname=ANY($2::text[]) OR
             (n.nspname='df' AND c.relname='df_schema_migrations')))""",
        list(_SYSTEM),
        list(_SIGNATURES),
    ):
        raise ProbeFailure("egress_blocked")
    migrations = await conn.fetch(
        """SELECT n.nspname, c.relkind::text,
        pg_catalog.has_table_privilege(c.oid,'SELECT') AS readable,
        EXISTS(SELECT 1 FROM pg_catalog.pg_attribute a
            WHERE a.attrelid=c.oid AND a.attname='version' AND NOT a.attisdropped
              AND a.atttypid IN ('pg_catalog.text'::pg_catalog.regtype,
                                 'pg_catalog.varchar'::pg_catalog.regtype)) AS safe_version
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE c.relname='schema_migrations' AND n.nspname <> ALL($1::text[])""",
        list(_SYSTEM),
    )
    for row in migrations:
        if row["relkind"] not in ("r", "p") or not row["readable"] or not row["safe_version"]:
            raise ProbeFailure("egress_blocked")
        schema = str(row["nspname"]).replace('"', '""')
        if await conn.fetchval(
            f'SELECT EXISTS(SELECT 1 FROM "{schema}"."schema_migrations" '  # noqa: S608
            "WHERE version ~ '^[0-9]{4}_[a-z0-9_]+$')"
        ):
            raise ProbeFailure("egress_blocked")


_TABLE_SQL = """
SELECT n.nspname AS schema,c.relname AS name,c.relkind::text AS kind,
       pg_catalog.has_table_privilege(c.oid,'INSERT, UPDATE, DELETE') AS writable
  FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname=ANY($1::text[]) AND c.relkind IN ('r','p','v','m','f')
   AND pg_catalog.has_table_privilege(c.oid,'SELECT')
 ORDER BY n.nspname,c.relname LIMIT 5001
"""


# Keep connectivity probe cheap: estimates and comments are only requested
# by actual discovery, never by the enable/health probe.
_DISCOVERY_TABLE_SQL = """
SELECT n.nspname AS schema,c.relname AS name,c.relkind::text AS kind,
       c.oid::bigint AS relation_oid,
       CASE WHEN c.relkind IN ('r','p','m') AND c.reltuples>=0
            THEN c.reltuples::bigint END AS row_estimate,
       CASE WHEN c.relkind IN ('r','m') THEN pg_catalog.pg_total_relation_size(c.oid)
            END AS bytes_estimate,
       left(coalesce(pg_catalog.obj_description(c.oid,'pg_class'),''),1000) AS comment
  FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname=ANY($1::text[]) AND c.relkind IN ('r','p','v','m','f')
   AND pg_catalog.has_table_privilege(c.oid,'SELECT')
 ORDER BY n.nspname,c.relname LIMIT 5001
"""


def _allowed(config: PostgresConfig, schema: str, name: str) -> bool:
    candidates = (name, f"{schema}.{name}")
    includes = config.include_tables
    excludes = config.exclude_tables
    return (
        not includes or any(fnmatchcase(x, pat) for pat in includes for x in candidates)
    ) and not any(fnmatchcase(x, pat) for pat in excludes for x in candidates)


def _category(exc: Exception) -> str:
    if isinstance(exc, (EgressDenied, ProbeFailure)):
        return exc.category
    if isinstance(exc, ssl.SSLError):
        return "tls_failed"
    if isinstance(exc, ConnectionRefusedError):
        return "connect_refused"
    if isinstance(exc, TimeoutError):
        return "timeout"
    state = getattr(exc, "sqlstate", None)
    if state in ("28P01", "28000"):
        return "auth_failed"
    if state == "3D000":
        return "database_not_found"
    if state == "42501":
        return "permission_denied"
    return "unknown"


async def probe_postgres(
    config: PostgresConfig,
    password: Secret,
    policy: EgressPolicy,
    *,
    allow_actions: bool = False,
    clock: Clock = SYSTEM_CLOCK,
) -> ProbeResult:
    start = time.monotonic()
    version = ""
    warnings: tuple[str, ...] = ()
    category = "ok"
    conn: Any = None
    try:
        async with asyncio.timeout(20):
            conn = await _connect(config, password, policy, statement_timeout=5)
            async with conn.transaction(readonly=True):
                if await conn.fetchval("SELECT 1") != 1:
                    raise ProbeFailure("protocol_error")
                if int(await conn.fetchval("SHOW server_version_num")) < 120000:
                    raise ProbeFailure("protocol_error")
                version = str(await conn.fetchval("SHOW server_version"))
                await _deny_internal_database(conn)
                tables = await conn.fetch(_TABLE_SQL, list(config.schemas))
                if not tables:
                    raise ProbeFailure("permission_denied")
                if not allow_actions and any(row["writable"] for row in tables):
                    warnings = ("account_not_read_only",)
    except Exception as exc:
        category = _category(exc)
        version = ""
        warnings = ()
    finally:
        if conn is not None:
            await _close_confirmed(conn)
    return ProbeResult(
        category == "ok",
        category,
        warnings,
        version,
        int((time.monotonic() - start) * 1000),
        clock.now(),
    )


def _logical(native: str, udt: str, precision: int | None, scale: int | None) -> str:
    if native == "ARRAY" or native in ("json", "jsonb"):
        return "json"
    if native in ("smallint", "integer", "bigint"):
        return "integer"
    if native == "numeric":
        if (
            precision is not None
            and scale is not None
            and 1 <= precision <= 38
            and 0 <= scale <= precision
        ):
            return f"decimal({precision},{scale})"
        return "unknown"
    if native in ("real", "double precision"):
        return "float"
    if native in ("text", "character varying", "character", "interval", "money") or udt == "hstore":
        return "string"
    return {
        "boolean": "boolean",
        "date": "date",
        "time without time zone": "time",
        "timestamp without time zone": "timestamp",
        "timestamp with time zone": "timestamptz",
        "bytea": "binary",
        "uuid": "uuid",
    }.get(native, "unknown")


_COLUMN_SQL = """
SELECT col.column_name,col.ordinal_position,col.data_type,col.udt_name,col.numeric_precision,
       col.numeric_scale,col.is_nullable,
       left(coalesce(pg_catalog.col_description(c.oid,a.attnum),''),1000) AS comment
 FROM information_schema.columns col
 JOIN pg_catalog.pg_namespace n ON n.nspname=col.table_schema
 JOIN pg_catalog.pg_class c ON c.relnamespace=n.oid AND c.relname=col.table_name
 JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attname=col.column_name
 WHERE col.table_schema=$1 AND col.table_name=$2 AND a.attnum>0 AND NOT a.attisdropped
 ORDER BY col.ordinal_position LIMIT 1001
"""

_PK_SQL = """
SELECT a.attname AS name FROM pg_catalog.pg_class c
 JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 JOIN pg_catalog.pg_index i ON i.indrelid=c.oid AND i.indisprimary AND i.indisvalid
 CROSS JOIN LATERAL pg_catalog.unnest(i.indkey) WITH ORDINALITY AS k(attnum,ord)
 JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.attnum
 WHERE n.nspname=$1 AND c.relname=$2 AND k.ord<=i.indnkeyatts
 ORDER BY k.ord LIMIT 1001
"""


async def discover_postgres(
    config: PostgresConfig, password: Secret, policy: EgressPolicy
) -> Discovery:
    conn: Any = None
    result: list[TableInfo] = []
    truncated = False
    remaining_columns = 100_000
    try:
        async with asyncio.timeout(600):
            conn = await _connect(config, password, policy, statement_timeout=30)
            async with conn.transaction(readonly=True, isolation="repeatable_read"):
                await _deny_internal_database(conn)
                database_identity = await read_database_identity(conn)
                tables = await conn.fetch(_DISCOVERY_TABLE_SQL, list(config.schemas))
                truncated = len(tables) > 5000
                for row in tables[:5000]:
                    schema, name = str(row["schema"]), str(row["name"])
                    if not _allowed(config, schema, name):
                        continue
                    if remaining_columns == 0:
                        truncated = True
                        break
                    raw = await conn.fetch(_COLUMN_SQL, schema, name)
                    limit = min(1000, remaining_columns)
                    truncated = truncated or len(raw) > limit
                    columns = tuple(
                        ColumnInfo(
                            str(col["column_name"]),
                            int(col["ordinal_position"]),
                            str(col["data_type"]),
                            _logical(
                                str(col["data_type"]),
                                str(col["udt_name"]),
                                col["numeric_precision"],
                                col["numeric_scale"],
                            ),
                            col["is_nullable"] == "YES",
                            str(col.get("comment") or ""),
                        )
                        for col in raw[:limit]
                    )
                    remaining_columns -= len(columns)
                    pk_rows = await conn.fetch(_PK_SQL, schema, name)
                    primary_key = tuple(str(pk["name"]) for pk in pk_rows[:1000])
                    names = {column.name for column in columns}
                    if len(pk_rows) > 1000 or any(key not in names for key in primary_key):
                        # Partial metadata must never masquerade as a complete PK.
                        primary_key = ()
                        truncated = True
                    result.append(
                        TableInfo(
                            schema,
                            name,
                            str(row["kind"]),
                            columns,
                            primary_key,
                            str(row.get("comment") or ""),
                            row.get("row_estimate"),
                            row.get("bytes_estimate"),
                            RelationIdentity.parse(database_identity, row.get("relation_oid")),
                        )
                    )
    except Exception as exc:
        raise ProbeFailure(_category(exc)) from None
    finally:
        if conn is not None:
            await _close_confirmed(conn)
    return Discovery(tuple(result), truncated)
