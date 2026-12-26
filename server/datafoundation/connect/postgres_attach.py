"""Typed one-use PostgreSQL attachment proof; not registered as queryable.

Single-mode, explicitly plaintext, one schema and one direct ordinary table.
Actual locked scanner identity and strong internal DB signatures must match the
pinned asyncpg preflight. A credential is consumed once, never stored in
SnapshotSpec or a long-lived desired cache entry. Product publication is separate.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

import asyncpg
import duckdb

from datafoundation.config import Secret, Settings
from datafoundation.store import Database, Tx

from . import postgres_tls
from .credentials import CredentialEpoch, read_credential_epoch
from .egress import EgressPolicy, PinnedTarget, Rule, canonical, pin_target, policy_from_settings
from .native_identity import (
    DB_IDENTITY_SQL,
    BoundIdentity,
    DatabaseIdentity,
    RelationIdentity,
    parse_bound,
    read_database_identity,
)
from .postgres import (
    _SIGNATURES,
    _SYSTEM,
    _close,
    _deny_internal_database,
    _ensure_closed,
    _logical,
)
from .repository import load_password
from .source import PostgresConfig, parse_database_config
from .source_slots import SourceCloseUnconfirmed

if TYPE_CHECKING:
    from .postgres_guard import SourceGuard

# First verified scanner subset; no domain/array/extension or view SQL support.
_NATIVE = {
    "smallint": "int2",
    "integer": "int4",
    "bigint": "int8",
    "numeric": "numeric",
    "text": "text",
    "character varying": "varchar",
    "character": "bpchar",
    "boolean": "bool",
}
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,62}$")
_ALIAS = re.compile(r"^src_[a-z][a-z0-9_]{1,31}$")


class AttachUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("source_unreachable")


@dataclass(frozen=True)
class BindColumn:
    name: str
    native_type: str
    logical_type: str
    engine_type: str


@dataclass(frozen=True)
class _Binding:
    tenant: UUID
    source: UUID
    dataset: UUID
    version: int
    credential_version: int
    source_stamp: datetime
    dataset_stamp: datetime
    discovery: UUID
    original_discovery: UUID
    native_identity: BoundIdentity = field(repr=False)
    table: str
    alias: str
    config: PostgresConfig = field(repr=False)
    policy: EgressPolicy = field(repr=False)
    concurrency: int
    timeout: int
    columns: tuple[BindColumn, ...]
    rule_expiry: datetime | None
    credential_epoch: CredentialEpoch | None = None


@dataclass(frozen=True)
class _Identity:
    database: str
    username: str
    address: str
    port: int
    readonly: str
    version: int


class _OneUse:
    def __init__(self, secret: Secret) -> None:
        self._secret: Secret | None = secret
        self._lock = threading.Lock()

    def take(self) -> Secret:
        with self._lock:
            secret, self._secret = self._secret, None
            if secret is None:
                raise AttachUnavailable()
            return secret

    def discard(self) -> None:
        with self._lock:
            self._secret = None


@dataclass(frozen=True)
class PreparedPostgres:
    binding: _Binding = field(repr=False)
    target: PinnedTarget = field(repr=False)
    identity: _Identity = field(repr=False)
    table_oid: int
    expires: float
    _password: _OneUse = field(repr=False, compare=False)
    guard: SourceGuard | None = field(default=None, repr=False, compare=False)
    effective_timeout_ms: int | None = None

    def discard(self) -> None:
        self._password.discard()


async def _binding(
    db: Database,
    settings: Settings,
    tenant: UUID,
    source: UUID,
    version: int,
    dataset: UUID,
    *,
    credential: bool = False,
) -> tuple[_Binding, Secret | None, datetime]:
    async with db.in_tenant(tenant) as tx:
        return await binding_tx(
            tx, settings, tenant, source, version, dataset, credential=credential
        )


async def binding_tx(
    tx: Tx,
    settings: Settings,
    tenant: UUID,
    source: UUID,
    version: int,
    dataset: UUID,
    *,
    credential: bool = False,
    lock: bool = False,
) -> tuple[_Binding, Secret | None, datetime]:
    if (
        not all(isinstance(v, UUID) for v in (tenant, source, dataset))
        or type(version) is not int
        or version < 1
    ):
        raise AttachUnavailable()
    sql = """SELECT s.key,s.config::text,s.config_version,s.credential_version,
        s.updated_at AS source_stamp,s.max_concurrency,s.query_timeout_seconds,
        d.updated_at AS dataset_stamp,d.physical::text
        FROM df.sources s JOIN df.tenants t ON t.id=s.tenant_id
        JOIN df.datasets d ON d.tenant_id=s.tenant_id AND d.source_id=s.id
        WHERE s.tenant_id=$1 AND s.id=$2 AND s.config_version=$3 AND d.id=$4
        AND t.status='active' AND s.type='postgresql' AND s.lifecycle='enabled'
        AND s.connectivity_status='ok' AND s.connectivity_config_version=s.config_version
        AND d.kind='federated' AND d.origin='table' AND d.schema_drift IS NULL"""
    if lock:
        sql += " FOR SHARE OF s,d"
    row = await tx.fetchrow(sql, tenant, source, version, dataset)
    if row is None:
        raise AttachUnavailable()
    config = parse_database_config(
        "postgresql",
        "single" if settings.deploy_mode == "single" else "saas",
        json.loads(row["config"]),
    )
    physical = json.loads(row["physical"])
    if (
        not isinstance(config, PostgresConfig)
        or settings.deploy_mode != "single"
        or config.sslmode not in {"disable", "verify-full"}
        or (config.sslmode == "disable" and config.sslrootcert_pem is not None)
        or len(config.schemas) != 1
        or not all(
            _NAME.fullmatch(val) for val in (config.database, config.username, config.schemas[0])
        )
        or config.schemas[0].startswith("pg_")
        or config.schemas[0] in {"df", "information_schema"}
        or set(physical) != {"schema", "table", "config_version", "discovery_id", "native_identity"}
        or type(physical["config_version"]) is not int
        or physical["config_version"] != version
        or not isinstance(physical["discovery_id"], str)
        or str(UUID(physical["discovery_id"])) != physical["discovery_id"]
        or parse_bound(physical["native_identity"], version) is None
        or physical["schema"] != config.schemas[0]
        or not isinstance(physical["table"], str)
        or not _NAME.fullmatch(physical["table"])
        or not _ALIAS.fullmatch(f"src_{row['key']}")
        or not 1 <= row["max_concurrency"] <= 16
        or not 1 <= row["query_timeout_seconds"] <= 300
    ):
        raise AttachUnavailable()
    latest = await tx.fetchrow(
        """SELECT id,config_version,truncated FROM df.source_discoveries
        WHERE tenant_id=$1 AND source_id=$2 AND status='succeeded'
        ORDER BY seq DESC LIMIT 1""",
        tenant,
        source,
    )
    if latest is None or latest["truncated"] or latest["config_version"] != version:
        raise AttachUnavailable()
    # If retained, the original discovery evidence must be this source's
    # complete successful batch. Retention may prune older evidence; its
    # trusted immutable ID remains on the registered binding.
    original = await tx.fetchrow(
        """SELECT source_id,config_version,status,truncated FROM df.source_discoveries
        WHERE tenant_id=$1 AND id=$2""",
        tenant,
        UUID(physical["discovery_id"]),
    )
    if original is not None and (
        original["source_id"] != source
        or original["config_version"] != version
        or original["status"] != "succeeded"
        or original["truncated"]
    ):
        raise AttachUnavailable()
    obj = await tx.fetchrow(
        """SELECT id,native_identity::text FROM df.source_objects
        WHERE tenant_id=$1 AND discovery_id=$2
        AND schema_name=$3 AND object_name=$4 AND object_kind='table'""",
        tenant,
        latest["id"],
        physical["schema"],
        physical["table"],
    )
    if obj is None:
        raise AttachUnavailable()
    bound_identity = parse_bound(physical["native_identity"], version)
    if bound_identity is None or parse_bound(obj["native_identity"], version) != bound_identity:
        raise AttachUnavailable()
    source_columns = await tx.fetch(
        """SELECT name,native_type,logical_type FROM df.source_object_columns
        WHERE tenant_id=$1 AND object_id=$2 LIMIT 1001""",
        tenant,
        obj["id"],
    )
    registered = await tx.fetch(
        """SELECT name,source_column,logical_type,engine_type FROM df.dataset_columns
        WHERE tenant_id=$1 AND dataset_id=$2 AND removed_at IS NULL AND NOT is_system
        ORDER BY ordinal,id LIMIT 1001""",
        tenant,
        dataset,
    )
    if len(source_columns) > 1000 or not 1 <= len(registered) <= 1000:
        raise AttachUnavailable()
    by_name = {col["name"]: col for col in source_columns}
    columns = []
    for column in registered:
        raw = column["source_column"] or column["name"]
        actual = by_name.get(raw)
        if (
            actual is None
            or not _NAME.fullmatch(raw)
            or actual["native_type"] not in _NATIVE
            or actual["logical_type"] != column["logical_type"]
        ):
            raise AttachUnavailable()
        columns.append(
            BindColumn(raw, actual["native_type"], actual["logical_type"], column["engine_type"])
        )
    if len({col.name for col in columns}) != len(columns):
        raise AttachUnavailable()
    rules = await tx.fetch(
        """SELECT kind,host,cidr::text,expires_at FROM df.tenant_egress_rules
        WHERE tenant_id=$1 AND (expires_at IS NULL OR expires_at>clock_timestamp())
        ORDER BY id""",
        tenant,
    )
    policy = policy_from_settings(
        settings,
        platform_allow=tuple(
            Rule.parse(r["host"] or r["cidr"]) for r in rules if r["kind"] == "allow"
        ),
        platform_restrict=tuple(
            Rule.parse(r["host"] or r["cidr"]) for r in rules if r["kind"] == "restrict"
        ),
    )
    expiry = min((r["expires_at"] for r in rules if r["expires_at"] is not None), default=None)
    now = await tx.fetchval("SELECT clock_timestamp()")
    epoch = await read_credential_epoch(tx, settings.master_key, settings.master_key_previous)
    password = (
        await load_password(
            tx,
            tenant,
            source,
            row["credential_version"],
            settings.master_key,
            previous=settings.master_key_previous,
        )
        if credential
        else None
    )
    if (
        credential
        and await read_credential_epoch(tx, settings.master_key, settings.master_key_previous)
        != epoch
    ):
        raise AttachUnavailable()
    return (
        _Binding(
            tenant,
            source,
            dataset,
            version,
            row["credential_version"],
            row["source_stamp"],
            row["dataset_stamp"],
            latest["id"],
            UUID(physical["discovery_id"]),
            bound_identity,
            physical["table"],
            f"src_{row['key']}",
            config,
            policy,
            row["max_concurrency"],
            row["query_timeout_seconds"],
            tuple(columns),
            expiry,
            epoch,
        ),
        password,
        now,
    )


_IDENTITY = """SELECT current_database()::text,current_user::text,
pg_catalog.host(pg_catalog.inet_server_addr()),pg_catalog.inet_server_port(),
current_setting('transaction_read_only')::text,current_setting('server_version_num')::integer"""
_TABLE = """SELECT c.oid::bigint,c.relkind::text,pg_catalog.has_table_privilege(c.oid,'SELECT')
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname={schema} AND c.relname={table}"""
_COLUMNS = """SELECT col.column_name,col.data_type,col.udt_name,col.udt_schema,col.domain_name,
col.numeric_precision,col.numeric_scale,a.attgenerated::text
FROM information_schema.columns col
JOIN pg_catalog.pg_namespace n ON n.nspname=col.table_schema
JOIN pg_catalog.pg_class c ON c.relnamespace=n.oid AND c.relname=col.table_name
JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attname=col.column_name
WHERE col.table_schema={schema} AND col.table_name={table} AND a.attnum>0 AND NOT a.attisdropped
ORDER BY col.ordinal_position LIMIT 1001"""


def _identity(row: Any, binding: _Binding, target: PinnedTarget) -> _Identity:
    if row is None or len(row) != 6:
        raise AttachUnavailable()
    value = _Identity(*row)
    if (
        value.database != binding.config.database
        or value.username != binding.config.username
        or canonical(ipaddress.ip_address(value.address)) != canonical(target.ip)
        or value.port != target.port
        or value.readonly != "on"
        or value.version < 120000
    ):
        raise AttachUnavailable()
    return value


def _table_identity(relation: Any, raw: Any, columns: tuple[BindColumn, ...]) -> int:
    if (
        relation is None
        or len(relation) != 3
        or type(relation[0]) is not int
        or relation[0] <= 0
        or tuple(relation[1:]) != ("r", True)
        or len(raw) > 1000
    ):
        raise AttachUnavailable()
    by_name = {row[0]: row for row in raw}
    for col in columns:
        row = by_name.get(col.name)
        if (
            row is None
            or row[1] != col.native_type
            or row[2] != _NATIVE[col.native_type]
            or row[3] != "pg_catalog"
            or row[4] is not None
            or row[7] == "v"
            or _logical(row[1], row[2], row[5], row[6]) != col.logical_type
        ):
            raise AttachUnavailable()
    return relation[0]


async def _preflight(
    binding: _Binding, password: Secret, target: PinnedTarget
) -> tuple[_Identity, int]:
    config = binding.config
    conn: Any = None
    try:
        async with asyncio.timeout(20):
            if config.sslmode == "verify-full":
                conn = await postgres_tls.connect_verify_full(
                    config,
                    target,
                    password,
                    statement_timeout=5,
                    server_settings={
                        "default_transaction_read_only": "on",
                        "statement_timeout": "5000",
                        "search_path": "pg_catalog",
                    },
                )
            else:
                conn = await asyncpg.connect(
                    host=str(target.ip),
                    port=target.port,
                    database=config.database,
                    user=config.username,
                    password=password.reveal(),
                    ssl=False,
                    timeout=config.connect_timeout_seconds,
                    command_timeout=5,
                    server_settings={
                        "default_transaction_read_only": "on",
                        "statement_timeout": "5000",
                        "search_path": "pg_catalog",
                    },
                )
            async with conn.transaction(readonly=True):
                if (
                    config.sslmode == "verify-full"
                    and await conn.fetchval(
                        "SELECT ssl AND version IN ('TLSv1.2','TLSv1.3') "
                        "FROM pg_catalog.pg_stat_ssl "
                        "WHERE pid=pg_catalog.pg_backend_pid()"
                    )
                    is not True
                ):
                    raise AttachUnavailable()
                identity = _identity(await conn.fetchrow(_IDENTITY), binding, target)
                await _deny_internal_database(conn)
                schema = config.schemas[0]
                relation = await conn.fetchrow(
                    _TABLE.format(schema="$1", table="$2"), schema, binding.table
                )
                raw = await conn.fetch(
                    _COLUMNS.format(schema="$1", table="$2"), schema, binding.table
                )
                oid = _table_identity(relation, raw, binding.columns)
                db_identity = await read_database_identity(conn)
                actual = RelationIdentity.parse(db_identity, oid)
                if actual is None or actual.bind(binding.version) != binding.native_identity:
                    raise AttachUnavailable()
                return identity, oid
    finally:
        if conn is not None:
            try:
                await _close(conn)
            finally:
                _ensure_closed(conn)


async def prepare_postgres(
    db: Database,
    settings: Settings,
    tenant: UUID,
    source: UUID,
    version: int,
    dataset: UUID,
    *,
    expected_binding: _Binding | None = None,
) -> PreparedPostgres:
    try:
        binding, password, _ = await _binding(
            db, settings, tenant, source, version, dataset, credential=True
        )
        if (
            (expected_binding is not None and binding != expected_binding)
            or password is None
            or not 1 <= len(password.reveal()) <= 512
            or any(ord(c) < 32 or ord(c) == 127 for c in password.reveal())
        ):
            raise AttachUnavailable()
        target = await pin_target(binding.policy, binding.config.host, binding.config.port)
        fresh, fresh_password, _ = await _binding(
            db, settings, tenant, source, version, dataset, credential=True
        )
        if fresh != binding or fresh_password != password:
            raise AttachUnavailable()
        identity, oid = await _preflight(binding, password, target)
        current, _, now = await _binding(db, settings, tenant, source, version, dataset)
        if current != binding:
            raise AttachUnavailable()
        life = 30.0
        if binding.rule_expiry is not None:
            life = min(life, (binding.rule_expiry - now).total_seconds())
        if life <= 0:
            raise AttachUnavailable()
        return PreparedPostgres(
            binding, target, identity, oid, time.monotonic() + life, _OneUse(password)
        )
    except SourceCloseUnconfirmed:
        raise
    except Exception:
        raise AttachUnavailable() from None


async def verify_prepared_current(
    db: Database, settings: Settings, prepared: PreparedPostgres
) -> None:
    """Trusted caller checks before build and again before publishing/returning data."""
    b = prepared.binding
    try:
        if time.monotonic() >= prepared.expires:
            raise AttachUnavailable()
        current, _, _ = await _binding(db, settings, b.tenant, b.source, b.version, b.dataset)
        if current != b:
            raise AttachUnavailable()
    except Exception:
        prepared.discard()
        raise AttachUnavailable() from None


async def verify_prepared_tx(tx: Tx, settings: Settings, prepared: PreparedPostgres) -> None:
    """Final local same-transaction metadata recheck; no network or credential."""
    b = prepared.binding
    try:
        if time.monotonic() >= prepared.expires:
            raise AttachUnavailable()
        current, _, _ = await binding_tx(
            tx, settings, b.tenant, b.source, b.version, b.dataset, lock=True
        )
        if current != b:
            raise AttachUnavailable()
    except Exception:
        raise AttachUnavailable() from None


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _ident(value: str) -> str:
    if not _NAME.fullmatch(value):
        raise AttachUnavailable()
    return '"' + value + '"'


def _native(con: duckdb.DuckDBPyConnection, alias: str, sql: str) -> list[Any]:
    # Private fixed trusted metadata queries only; never accept user SQL here.
    if not _ALIAS.fullmatch(alias):
        raise AttachUnavailable()
    return con.execute(f"SELECT * FROM postgres_query({_lit(alias)},{_lit(sql)})").fetchall()  # noqa: S608


def _native_fingerprint(con: duckdb.DuckDBPyConnection, alias: str) -> None:
    system = ",".join(_lit(x) for x in _SYSTEM)
    signatures = ",".join(_lit(x) for x in _SIGNATURES)
    blocked = _native(
        con,
        alias,
        "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "  # noqa: S608
        "ON n.oid=c.relnamespace WHERE n.nspname NOT IN ("
        + system
        + ") AND (c.relname IN ("
        + signatures
        + ") OR (n.nspname='df' AND c.relname='df_schema_migrations')))",
    )
    if blocked != [(False,)]:
        raise AttachUnavailable()
    migrations = _native(
        con,
        alias,
        "SELECT n.nspname::text,c.relkind::text,pg_catalog.has_table_privilege(c.oid,'SELECT'),"  # noqa: S608
        "EXISTS(SELECT 1 FROM pg_catalog.pg_attribute a WHERE a.attrelid=c.oid "
        "AND a.attname='version' "
        "AND NOT a.attisdropped AND a.atttypid IN ('pg_catalog.text'::pg_catalog.regtype,"
        "'pg_catalog.varchar'::pg_catalog.regtype)) FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE c.relname='schema_migrations' "
        "AND n.nspname NOT IN (" + system + ") LIMIT 1001",
    )
    if len(migrations) > 1000:
        raise AttachUnavailable()
    for schema, kind, readable, safe_version in migrations:
        if kind not in {"r", "p"} or not readable or not safe_version:
            raise AttachUnavailable()
        # Native metadata supplies schema; exact quote escaping only.
        safe_schema = '"' + schema.replace('"', '""') + '"'
        if _native(
            con,
            alias,
            "SELECT EXISTS(SELECT 1 FROM "  # noqa: S608
            + safe_schema
            + ".\"schema_migrations\" WHERE version ~ '^[0-9]{4}_[a-z0-9_]+$')",
        ) != [(False,)]:
            raise AttachUnavailable()


def attach_prepared(
    con: duckdb.DuckDBPyConnection, tenant: UUID, prepared: PreparedPostgres
) -> None:
    """Called only by verified factory before lock; caller owns any failed native instance."""
    b = prepared.binding
    try:
        if (
            b.tenant != tenant
            or time.monotonic() >= prepared.expires
            or not _ALIAS.fullmatch(b.alias)
            or prepared.target.host != b.config.host
            or prepared.target.port != b.config.port
            or not 1 <= b.concurrency <= 16
            or b.config.sslmode not in {"disable", "verify-full"}
            or (prepared.guard is not None and not postgres_tls.federated_tls_supported(b.config))
            or (b.config.sslmode == "verify-full" and prepared.guard is None)
        ):
            raise AttachUnavailable()
        current = con.execute(
            """SELECT current_setting('lock_configuration'),
            current_setting('enable_external_access'),
            current_setting('allow_persistent_secrets'),current_setting('autoload_known_extensions'),
            current_setting('autoinstall_known_extensions'),current_setting('allow_unsigned_extensions'),
            current_setting('allow_community_extensions')"""
        ).fetchone()
        if current != (False, True, False, False, False, False, False):
            raise AttachUnavailable()
        if duckdb.__version__ != "2.0.1" or con.execute(
            "SELECT extension_version FROM duckdb_extensions() "
            "WHERE extension_name='postgres_scanner' AND loaded"
        ).fetchone() != ("8b9d0bbe8d",):
            raise AttachUnavailable()
        con.execute("SET enable_logging=false")
        if con.execute("SELECT current_setting('enable_logging')").fetchone() != (0,):
            raise AttachUnavailable()
        pool_limit = 1 if prepared.guard is not None else b.concurrency
        con.execute(f"SET pg_pool_max_connections={pool_limit}")
        con.execute("SET pg_pool_acquire_mode='wait'")
        con.execute("SET pg_pool_wait_timeout_millis=5000")
        con.execute("SET pg_pool_idle_timeout_millis=60000")
        password = prepared._password.take()
        target, config = prepared.target, b.config
        secret = f"{b.alias}_secret"
        fallback_ms = (min(b.timeout, 30) + 5) * 1000
        if prepared.guard is not None:
            from .postgres_guard import source_fallback_ms

            fallback_ms = source_fallback_ms(prepared)
        options = f"-c default_transaction_read_only=on -c statement_timeout={fallback_ms}"
        tls_options = "SSLMODE 'disable'"
        if config.sslmode == "verify-full":
            if prepared.guard is None:
                raise AttachUnavailable()
            rootcert = prepared.guard.native_rootcert(prepared)
            tls_options = f"SSLMODE 'verify-full', SSLROOTCERT {_lit(rootcert)}, SSLSNI '1'"
        con.execute(  # noqa: S608
            f"CREATE SECRET {secret} (TYPE postgres, HOST {_lit(target.host)}, "
            f"HOSTADDR {_lit(str(target.ip))}, PORT {target.port}, "
            f"DATABASE {_lit(config.database)}, USER {_lit(config.username)}, "
            f"PASSWORD {_lit(password.reveal())}, {tls_options}, CONNECT_TIMEOUT "
            f"{config.connect_timeout_seconds}, APPLICATION_NAME 'datafoundation', "
            f"OPTIONS {_lit(options)})"
        )
        con.execute(  # noqa: S608
            f"ATTACH '' AS {b.alias} (TYPE postgres, SECRET {secret}, "
            f"READ_ONLY, SCHEMA {_lit(config.schemas[0])})"
        )
        actual = _native(con, b.alias, _IDENTITY)
        if len(actual) != 1 or _identity(actual[0], b, target) != prepared.identity:
            raise AttachUnavailable()
        if config.sslmode == "verify-full" and _native(
            con,
            b.alias,
            "SELECT ssl AND version IN ('TLSv1.2','TLSv1.3') "
            "FROM pg_catalog.pg_stat_ssl "
            "WHERE pid=pg_catalog.pg_backend_pid()",
        ) != [(True,)]:
            raise AttachUnavailable()
        _native_fingerprint(con, b.alias)
        relation = _native(
            con, b.alias, _TABLE.format(schema=_lit(config.schemas[0]), table=_lit(b.table))
        )
        raw = _native(
            con, b.alias, _COLUMNS.format(schema=_lit(config.schemas[0]), table=_lit(b.table))
        )
        native_oid = _table_identity(relation[0] if len(relation) == 1 else None, raw, b.columns)
        if native_oid != prepared.table_oid:
            raise AttachUnavailable()
        db_rows = _native(con, b.alias, DB_IDENTITY_SQL)
        if len(db_rows) != 1:
            raise AttachUnavailable()
        native_db = DatabaseIdentity.parse(db_rows[0][0], db_rows[0][1])
        actual_identity = RelationIdentity.parse(native_db, native_oid)
        if actual_identity is None or actual_identity.bind(b.version) != b.native_identity:
            raise AttachUnavailable()
        # Native's physical column types must agree with registered metadata.
        selected = ",".join(_ident(c.name) for c in b.columns)
        physical = ".".join(_ident(x) for x in (b.alias, config.schemas[0], b.table))
        if prepared.guard is not None:
            from .postgres_guard import guarded_relation

            if _native(
                con,
                b.alias,
                "SELECT setting::integer FROM pg_catalog.pg_settings "
                "WHERE name='statement_timeout' AND unit='ms'",
            ) != [(fallback_ms,)]:
                raise AttachUnavailable()
            destination = guarded_relation(b.dataset)
            physical = ".".join(_ident(x) for x in destination)
            source_sql = prepared.guard.statement(prepared)
            con.execute(
                f"CREATE VIEW {physical} AS SELECT * "  # noqa: S608
                f"FROM postgres_query({_lit(b.alias)}, {_lit(source_sql)})"
            )
        described = con.execute(f"DESCRIBE SELECT {selected} FROM {physical}").fetchall()  # noqa: S608
        if [(r[0], r[1]) for r in described] != [(c.name, c.engine_type) for c in b.columns]:
            raise AttachUnavailable()
        if time.monotonic() >= prepared.expires:
            raise AttachUnavailable()
    except Exception:
        prepared.discard()
        raise AttachUnavailable() from None
