"""Reserved one-use local lake preparation; no registration or native attach.

Reads only the requested authorized tenant's catalog/envelope. A direct lake
role connection proves physical identity/ACL; initialize holds only its own
session advisory guard, not a metadata transaction, through native cleanup.
This does not make cross-instance initialization or production mounting safe.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import ssl
import stat
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import UUID

import asyncpg
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from datafoundation.config import Role, Secret, Settings
from datafoundation.store.db import Database, Tx
from datafoundation.store.key_epoch import EpochKeyring
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_journal_evidence import (
    ClaimedInitialization,
    LiveInitializationGuard,
)
from datafoundation.store.lake_journal_prepare import (
    bind_journal_claim,
    journal_guard_witness,
    journal_ring,
)
from datafoundation.store.lake_transport import connect_reserved_lake, reserved_tls_config
from datafoundation.store.sealing import CURRENT_KEK_ID, Sealed, ensure_master_key_canary, unseal
from datafoundation.store.selfcheck import _confirm_same_database, check_role

Intent = Literal["initialize", "open"]
SslMode = Literal["disable", "verify-full"]
Codec = Literal["zstd", "snappy"]
_LAKE_OWNER_KIND = "lake_catalog_password"
Failure = Literal[
    "disabled",
    "invalid_request",
    "origin_unverified",
    "catalog_unavailable",
    "catalog_invalid",
    "credential_invalid",
    "identity_unverified",
    "changed",
    "consumed",
    "not_consumed",
    "initialization_not_empty",
    "probe_failed",
    "initialization_busy",
    "guard_lost",
    "native_close_unconfirmed",
]


class LakePreparationError(Exception):
    def __init__(self, code: Failure) -> None:
        self.code = code
        super().__init__("lake_prepare_" + code)


@dataclass(frozen=True)
class _Endpoint:
    host: str = field(repr=False)
    hostaddr: str = field(repr=False)
    port: int
    database: str = field(repr=False)
    app_password: Secret = field(repr=False)
    sslmode: SslMode
    ca_pem: bytes | None = field(repr=False)

    def ssl_context(self) -> ssl.SSLContext | bool:
        if self.sslmode == "disable":
            return False
        if self.ca_pem is None:
            raise LakePreparationError("origin_unverified")
        # Compatibility/validation only. The actual role connections below
        # always use connect_reserved_lake's pre-auth verified-anchor adapter.
        try:
            reserved_tls_config(
                self.host, self.hostaddr, self.port, self.database, "df_app", self.ca_pem
            )
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cadata=self.ca_pem.decode("ascii"))
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            return context
        except Exception:
            raise LakePreparationError("origin_unverified") from None


def _ca_bytes(path: str) -> bytes:
    """Only canonical public certs leave the trusted CA reader."""
    expected = Path(path)
    if not expected.is_absolute() or expected.resolve(strict=True) != expected:
        raise LakePreparationError("origin_unverified")
    fd = os.open(expected, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= 65536:
            raise LakePreparationError("origin_unverified")
        raw = os.read(fd, 65537)
        if len(raw) != info.st_size:
            raise LakePreparationError("origin_unverified")
    finally:
        os.close(fd)
    if not re.fullmatch(
        rb"(?:\s*-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+"
        rb"-----END CERTIFICATE-----\s*)+",
        raw,
    ):
        raise LakePreparationError("origin_unverified")
    certs = x509.load_pem_x509_certificates(raw)
    if not certs:
        raise LakePreparationError("origin_unverified")
    return b"".join(c.public_bytes(Encoding.PEM) for c in certs)


def _endpoint(settings: Settings) -> _Endpoint:
    # Reserved independent native test only: numeric localhost, no host alias,
    # alternate target, implicit libpq options, DNS or TLS downgrade.
    try:
        parsed = urlsplit(settings.db_url.reveal())
        if parsed.scheme != "postgresql" or parsed.username != "df_app" or parsed.fragment:
            raise LakePreparationError("origin_unverified")
        if not parsed.hostname or not parsed.path.startswith("/") or not parsed.password:
            raise LakePreparationError("origin_unverified")
        address = ipaddress.ip_address(parsed.hostname)
        if not address.is_loopback:
            raise LakePreparationError("origin_unverified")
        host = str(address)
        app_password = Secret(unquote(parsed.password))
        database = unquote(parsed.path[1:])
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}", database):
            raise LakePreparationError("origin_unverified")
        port = parsed.port if parsed.port is not None else 5432
        if not 1 <= port <= 65535:
            raise LakePreparationError("origin_unverified")
        pairs = parse_qsl(parsed.query, strict_parsing=True, keep_blank_values=True)
        options = dict(pairs)
        if len(pairs) != len(options) or set(options) - {"sslmode", "sslrootcert"}:
            raise LakePreparationError("origin_unverified")
        if options == {"sslmode": "disable"} and settings.deploy_mode == "single":
            return _Endpoint(host, host, port, database, app_password, "disable", None)
        if set(options) == {"sslmode", "sslrootcert"} and options["sslmode"] == "verify-full":
            ca = _ca_bytes(options["sslrootcert"])
            result = _Endpoint(host, host, port, database, app_password, "verify-full", ca)
            result.ssl_context()
            return result
    except LakePreparationError:
        raise
    except (ValueError, TypeError, OSError, UnicodeError):
        raise LakePreparationError("origin_unverified") from None
    raise LakePreparationError("origin_unverified")


@dataclass(frozen=True)
class _Snapshot:
    identity: LakeCatalogIdentity
    intent: Intent
    catalog_updated: datetime
    tenant_updated: datetime
    provisioned_at: datetime | None
    encrypted: bool
    expire_older_than: timedelta
    delete_older_than: timedelta
    data_inlining_row_limit: int
    parquet_compression: Codec
    secret_id: UUID
    secret_version: int
    secret_updated: datetime
    envelope: Sealed = field(repr=False)


def _timestamp(value: object) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise LakePreparationError("catalog_invalid")
    return value


def _snapshot(identity: LakeCatalogIdentity, intent: Intent, row: dict[str, Any]) -> _Snapshot:
    expected = "provisioning" if intent == "initialize" else "active"
    if (
        row["tenant_status"] != "active"
        or row["lake_enabled"] is not True
        or row["status"] != expected
    ):
        raise LakePreparationError("catalog_unavailable")
    if (
        row["tenant_id"] != identity.tenant_id
        or row["metadata_schema"] != identity.metadata_schema
        or row["db_role"] != identity.db_role
        or row["data_path"] != identity.local_data_path
        or row["storage"] != "local"
        or row["ducklake_format"] != "1.1"
        or row["fixed_durations"] is not True
        or row["encrypted"] is not False  # local only; encrypted mode not demonstrated
    ):
        raise LakePreparationError("catalog_invalid")
    provisioned = row["provisioned_at"]
    if intent == "initialize":
        if provisioned is not None:
            raise LakePreparationError("catalog_invalid")
    else:
        _timestamp(provisioned)
    expiry, delete = row["expire_older_than"], row["delete_older_than"]
    inline, compression = row["data_inlining_row_limit"], row["parquet_compression"]
    if (
        not isinstance(expiry, timedelta)
        or not timedelta(days=1) <= expiry <= timedelta(days=90)
        or not isinstance(delete, timedelta)
        or delete < timedelta(hours=1)
        or type(inline) is not int
        or not 0 <= inline <= 100_000
        or compression not in ("zstd", "snappy")
    ):
        raise LakePreparationError("catalog_invalid")
    version, sid = row["secret_version"], row["secret_id"]
    if (
        not isinstance(sid, UUID)
        or type(version) is not int
        or version < 1
        or row["secret_tenant"] != identity.tenant_id
        or row["secret_owner"] != identity.tenant_id
        or row["secret_kind"] != _LAKE_OWNER_KIND
        or row["alg"] != "A256GCM"
        or row["kek_id"] != CURRENT_KEK_ID
        or CURRENT_KEK_ID != 1
    ):
        raise LakePreparationError("credential_invalid")
    return _Snapshot(
        identity,
        intent,
        _timestamp(row["catalog_updated"]),
        _timestamp(row["tenant_updated"]),
        provisioned,
        False,
        expiry,
        delete,
        inline,
        cast(Codec, compression),
        sid,
        version,
        _timestamp(row["secret_updated"]),
        Sealed(
            row["kek_id"],
            bytes(row["wrapped_dek"]),
            bytes(row["dek_nonce"]),
            bytes(row["nonce"]),
            bytes(row["ciphertext"]),
        ),
    )


async def _read(
    db: Database, settings: Settings, identity: LakeCatalogIdentity, intent: Intent
) -> _Snapshot:
    try:
        async with db.in_tenant(identity.tenant_id) as tx:
            row = await tx.fetchrow(
                """SELECT l.tenant_id,l.metadata_schema,l.db_role,l.data_path,l.storage,
                          l.encrypted,l.status,l.ducklake_format,l.expire_older_than,
                          l.delete_older_than,l.data_inlining_row_limit,l.parquet_compression,
                          l.provisioned_at,l.updated_at AS catalog_updated,
                          t.status AS tenant_status,t.lake_enabled,t.updated_at AS tenant_updated,
                          s.id AS secret_id,s.tenant_id AS secret_tenant,s.owner_id AS secret_owner,
                          s.owner_kind AS secret_kind,s.version AS secret_version,
                          s.updated_at AS secret_updated,s.alg,s.kek_id,s.wrapped_dek,s.dek_nonce,
                          s.nonce,s.ciphertext,
                          (EXTRACT(YEAR FROM l.expire_older_than)=0
                           AND EXTRACT(MONTH FROM l.expire_older_than)=0
                           AND EXTRACT(YEAR FROM l.delete_older_than)=0
                           AND EXTRACT(MONTH FROM l.delete_older_than)=0) AS fixed_durations
                   FROM df.tenant_lake_catalogs l
                   JOIN df.tenants t ON t.id=l.tenant_id
                   JOIN df.sealed_secrets s ON s.tenant_id=l.tenant_id
                     AND s.owner_kind='lake_catalog_password' AND s.owner_id=l.tenant_id
                   WHERE l.tenant_id=$1 FOR SHARE OF t,l,s""",
                identity.tenant_id,
            )
            if row is None:
                raise LakePreparationError("catalog_unavailable")
            snapshot = _snapshot(identity, intent, dict(row))
            canary_epoch = await tx.fetchval(
                "SELECT kek_id FROM df.platform_secrets WHERE name='master_key_canary' FOR SHARE"
            )
            if canary_epoch != CURRENT_KEK_ID:
                raise LakePreparationError("credential_invalid")
            try:
                await ensure_master_key_canary(tx, settings.master_key, create_missing=False)
            except Exception:
                raise LakePreparationError("credential_invalid") from None
            return snapshot
    except LakePreparationError:
        raise
    except Exception:
        raise LakePreparationError("catalog_invalid") from None


@dataclass(frozen=True)
class _Physical:
    system_identifier: int
    database_oid: int
    role_oid: int
    schema_oid: int
    schema_owner_oid: int


async def _database_identity(tx: Tx) -> tuple[int, int]:
    row = await tx.fetchrow(
        """SELECT s.system_identifier,d.oid::bigint AS database_oid
           FROM pg_catalog.pg_control_system() s CROSS JOIN pg_catalog.pg_database d
           WHERE d.datname=pg_catalog.current_database()"""
    )
    if (
        row is None
        or type(row["system_identifier"]) is not int
        or type(row["database_oid"]) is not int
    ):
        raise LakePreparationError("identity_unverified")
    return row["system_identifier"], row["database_oid"]


async def _prove_endpoint(db: Database, endpoint: _Endpoint) -> None:
    """Bind the configured application DSN to its existing runtime pool.

    Do this before opening a tenant credential envelope. A wrong target must
    not receive even an attempted tenant-role login.
    """
    conn: asyncpg.Connection | None = None
    try:
        conn = await connect_reserved_lake(
            host=endpoint.host,
            hostaddr=endpoint.hostaddr,
            port=endpoint.port,
            database=endpoint.database,
            user="df_app",
            password=endpoint.app_password,
            sslmode=endpoint.sslmode,
            ca_pem=endpoint.ca_pem,
            application="df-lake-reserved-target-proof",
        )
        async with conn.transaction():
            tx = Tx(conn)
            await tx.execute("SET LOCAL search_path=pg_catalog")
            await check_role(tx)
            if (
                await tx.fetchval(
                    "SELECT current_user='df_app' AND session_user='df_app'"
                    " AND pg_catalog.current_database()=$1"
                    " AND (SELECT ssl FROM pg_catalog.pg_stat_ssl"
                    " WHERE pid=pg_catalog.pg_backend_pid())=$2"
                    " AND (NOT $2 OR (SELECT version IN ('TLSv1.2','TLSv1.3') "
                    " FROM pg_catalog.pg_stat_ssl WHERE pid=pg_catalog.pg_backend_pid()))",
                    endpoint.database,
                    endpoint.sslmode == "verify-full",
                )
                is not True
            ):
                raise LakePreparationError("identity_unverified")
            physical = await _database_identity(tx)
            async with db.platform() as runtime:
                await runtime.execute("SET LOCAL search_path=pg_catalog")
                await check_role(runtime)
                if (
                    await runtime.fetchval("SELECT current_user='df_app' AND session_user='df_app'")
                    is not True
                ):
                    raise LakePreparationError("identity_unverified")
                if await _database_identity(runtime) != physical:
                    raise LakePreparationError("identity_unverified")
                await _confirm_same_database(runtime, tx)
    except LakePreparationError:
        raise
    except Exception:
        raise LakePreparationError("origin_unverified") from None
    finally:
        if conn is not None:
            try:
                await conn.close(timeout=2)
            except Exception:
                conn.terminate()


def _init_key(tenant: UUID) -> int:
    raw = hashlib.sha256(b"df-lake-init-guard-v1:" + tenant.bytes).digest()[:8]
    return int.from_bytes(raw, "big", signed=True)


@dataclass
class _InitGuard:
    conn: asyncpg.Connection = field(repr=False)
    key: int = field(repr=False)
    physical: _Physical = field(repr=False)
    identity: LakeCatalogIdentity = field(repr=False)
    hostaddr: str = field(repr=False)
    port: int
    sslmode: SslMode

    async def current(self) -> bool:
        if self.conn.is_closed():
            return False
        try:
            # Never reacquire a session lock: PostgreSQL advisory locks are
            # reentrant. Check the actual same backend and lock tag instead.
            key = self.key & ((1 << 64) - 1)
            held = await self.conn.fetchval(
                """SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_locks
                   WHERE locktype='advisory' AND pid=pg_catalog.pg_backend_pid()
                     AND classid=$1::oid AND objid=$2::oid AND objsubid=1 AND granted
                     AND database=$3::oid)""",
                key >> 32,
                key & ((1 << 32) - 1),
                self.physical.database_oid,
            )
            if held is not True:
                return False
            row = await self.conn.fetchrow(
                """SELECT r.oid::bigint AS role_oid,n.oid::bigint AS schema_oid,
                          n.nspowner::bigint AS schema_owner_oid,
                          s.system_identifier,d.oid::bigint AS database_oid,
                          pg_catalog.host(pg_catalog.inet_server_addr()) AS address,
                          pg_catalog.inet_server_port() AS port,
                          (SELECT ssl FROM pg_catalog.pg_stat_ssl
                           WHERE pid=pg_catalog.pg_backend_pid()) AS tls,
                          (SELECT version FROM pg_catalog.pg_stat_ssl
                           WHERE pid=pg_catalog.pg_backend_pid()) AS tls_version
                   FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_namespace n
                   CROSS JOIN pg_catalog.pg_control_system() s
                   CROSS JOIN pg_catalog.pg_database d
                   WHERE r.rolname=$1 AND r.rolname=current_user
                     AND current_user=session_user AND n.nspname=$2
                     AND d.datname=pg_catalog.current_database()
                     AND r.rolcanlogin AND NOT r.rolsuper AND NOT r.rolcreaterole
                     AND NOT r.rolcreatedb AND NOT r.rolbypassrls AND NOT r.rolreplication""",
                self.identity.db_role,
                self.identity.metadata_schema,
            )
            if (
                row is None
                or row["address"] != self.hostaddr
                or row["port"] != self.port
                or row["tls"] is not (self.sslmode == "verify-full")
                or (
                    self.sslmode == "verify-full"
                    and row["tls_version"] not in ("TLSv1.2", "TLSv1.3")
                )
            ):
                return False
            return (
                _Physical(
                    row["system_identifier"],
                    row["database_oid"],
                    row["role_oid"],
                    row["schema_oid"],
                    row["schema_owner_oid"],
                )
                == self.physical
            )
        except Exception:
            return False

    async def release(self) -> None:
        # Close the dedicated connection, never hand a lock-bearing session
        # back to a pool. This method is called only after actual native exit.
        try:
            await self.conn.close(timeout=2)
        except Exception:
            self.conn.terminate()
        if not self.conn.is_closed():
            raise LakePreparationError("native_close_unconfirmed")


async def _probe(
    db: Database, endpoint: _Endpoint, snapshot: _Snapshot, password: Secret
) -> tuple[_Physical, _InitGuard | None]:
    conn: asyncpg.Connection | None = None
    transfer = False
    try:
        conn = await connect_reserved_lake(
            host=endpoint.host,
            hostaddr=endpoint.hostaddr,
            port=endpoint.port,
            database=endpoint.database,
            user=snapshot.identity.db_role,
            password=password,
            sslmode=endpoint.sslmode,
            ca_pem=endpoint.ca_pem,
            application="df-lake-reserved-preflight",
        )
        async with conn.transaction():
            tx = Tx(conn)
            await tx.execute("SET LOCAL search_path=pg_catalog")
            init_key: int | None = None
            if snapshot.intent == "initialize":
                init_key = _init_key(snapshot.identity.tenant_id)
                held = await tx.fetchval(
                    "SELECT pg_catalog.pg_try_advisory_lock($1::bigint)", init_key
                )
                if held is not True:
                    raise LakePreparationError("initialization_busy")
            role = await tx.fetchrow(
                """SELECT r.oid::bigint AS role_oid,n.oid::bigint AS schema_oid,
                          n.nspowner::bigint AS schema_owner_oid,
                          (r.rolname=current_user AND current_user=session_user
                           AND r.rolcanlogin AND NOT r.rolsuper AND NOT r.rolcreaterole
                           AND NOT r.rolcreatedb AND NOT r.rolbypassrls
                           AND NOT r.rolreplication AND NOT r.rolinherit
                           AND r.rolconnlimit=20 AND r.oid=n.nspowner
                           AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_auth_members m
                                          WHERE m.member=r.oid)
                           AND pg_catalog.current_database()=$3
                           AND pg_catalog.has_database_privilege(r.oid,$3,'CONNECT')
                           AND NOT pg_catalog.has_database_privilege(r.oid,$3,'CREATE')
                           AND NOT pg_catalog.has_database_privilege(r.oid,$3,'TEMP')
                           AND pg_catalog.has_schema_privilege(r.oid,n.oid,'USAGE')
                           AND pg_catalog.has_schema_privilege(r.oid,n.oid,'CREATE')
                           AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_namespace x
                             WHERE x.oid<>n.oid
                               AND x.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
                               AND x.nspname NOT LIKE 'pg_temp_%'
                               AND x.nspname NOT LIKE 'pg_toast_temp_%'
                               AND (pg_catalog.has_schema_privilege(r.oid,x.oid,'USAGE')
                                    OR pg_catalog.has_schema_privilege(r.oid,x.oid,'CREATE')))
                          ) AS valid,
                          NOT EXISTS(SELECT 1 FROM pg_catalog.pg_depend j
                             WHERE j.refclassid='pg_catalog.pg_namespace'::pg_catalog.regclass
                               AND j.refobjid=n.oid)
                            AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_class c
                                           WHERE c.relnamespace=n.oid)
                            AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_proc p
                                           WHERE p.pronamespace=n.oid)
                            AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_type y
                                           WHERE y.typnamespace=n.oid) AS empty,
                          (SELECT ssl FROM pg_catalog.pg_stat_ssl
                           WHERE pid=pg_catalog.pg_backend_pid()) AS tls,
                          (SELECT version FROM pg_catalog.pg_stat_ssl
                           WHERE pid=pg_catalog.pg_backend_pid()) AS tls_version
                   FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_namespace n
                   WHERE r.rolname=$1 AND n.nspname=$2""",
                snapshot.identity.db_role,
                snapshot.identity.metadata_schema,
                endpoint.database,
            )
            if (
                role is None
                or role["valid"] is not True
                or role["tls"] is not (endpoint.sslmode == "verify-full")
                or (
                    endpoint.sslmode == "verify-full"
                    and role["tls_version"] not in ("TLSv1.2", "TLSv1.3")
                )
            ):
                raise LakePreparationError("identity_unverified")
            if snapshot.intent == "initialize" and role["empty"] is not True:
                raise LakePreparationError("initialization_not_empty")
            physical = await _database_identity(tx)
            async with db.platform() as runtime:
                await runtime.execute("SET LOCAL search_path=pg_catalog")
                await check_role(runtime)
                if (
                    await runtime.fetchval("SELECT current_user='df_app' AND session_user='df_app'")
                    is not True
                ):
                    raise LakePreparationError("identity_unverified")
                if await _database_identity(runtime) != physical:
                    raise LakePreparationError("identity_unverified")
                await _confirm_same_database(runtime, tx)
            result = _Physical(
                *physical,
                int(role["role_oid"]),
                int(role["schema_oid"]),
                int(role["schema_owner_oid"]),
            )
        if init_key is not None:
            guard = _InitGuard(
                conn,
                init_key,
                result,
                snapshot.identity,
                endpoint.hostaddr,
                endpoint.port,
                endpoint.sslmode,
            )
            if not await guard.current():
                raise LakePreparationError("guard_lost")
            transfer = True
            return result, guard
        return result, None
    except LakePreparationError:
        raise
    except Exception:
        raise LakePreparationError("probe_failed") from None
    finally:
        if conn is not None and not transfer:
            try:
                await conn.close(timeout=2)
            except Exception:
                conn.terminate()


@dataclass(frozen=True)
class LakeMountMaterial:
    identity: LakeCatalogIdentity = field(repr=False)
    intent: Intent
    role: Literal["server", "worker"]
    host: str = field(repr=False)
    hostaddr: str = field(repr=False)
    port: int
    database: str = field(repr=False)
    password: Secret = field(repr=False, compare=False)
    sslmode: SslMode
    ca_pem: bytes | None = field(repr=False)
    system_identifier: int = field(repr=False)
    database_oid: int = field(repr=False)
    role_oid: int = field(repr=False)
    schema_oid: int = field(repr=False)
    schema_owner_oid: int = field(repr=False)
    encrypted: bool
    expire_older_than: timedelta
    delete_older_than: timedelta
    data_inlining_row_limit: int
    parquet_compression: Codec


class PreparedLakeCatalog:
    """A process-local single-use transfer, never safe to serialize."""

    def __init__(self, db: Database, settings: Settings, endpoint: _Endpoint, snapshot: _Snapshot):
        self._db = db
        self._settings = settings
        self._endpoint = endpoint
        self._snapshot = snapshot
        self._taken = False
        self._closed = False
        self._invalid = False
        self._guard: _InitGuard | None = None
        self._journal_claim: ClaimedInitialization | None = None

    async def _current(self) -> None:
        if self._closed or self._invalid:
            raise LakePreparationError("consumed")
        try:
            if _endpoint(self._settings) != self._endpoint:
                raise LakePreparationError("changed")
            current = await _read(
                self._db, self._settings, self._snapshot.identity, self._snapshot.intent
            )
        except LakePreparationError:
            raise LakePreparationError("changed") from None
        if current != self._snapshot:
            raise LakePreparationError("changed")
        if self._journal_claim is not None:
            await self._journal_ring()

    async def _bind_journal_claim(self, claim: ClaimedInitialization) -> None:
        await bind_journal_claim(self, claim)

    async def _journal_ring(self) -> EpochKeyring:
        return await journal_ring(self)

    async def _journal_guard_witness(self) -> LiveInitializationGuard:
        return await journal_guard_witness(self)

    async def take(self) -> LakeMountMaterial:
        if self._taken or self._closed:
            raise LakePreparationError("consumed")
        self._taken = True  # before any await, including failure/cancellation
        s, ep = self._snapshot, self._endpoint
        try:
            await self._current()
            await _prove_endpoint(self._db, ep)
            await self._current()
            try:
                aad = f"{s.identity.tenant_id}|{s.identity.tenant_id}|{s.secret_version}".encode()
                if self._journal_claim is None:
                    raw = unseal(self._settings.master_key, s.envelope, aad)
                else:
                    # Authenticate actual stable epoch immediately before
                    # decrypting. No legacy canary substitutes for this check.
                    ring = await self._journal_ring()
                    raw = ring.open(s.envelope, aad)
                value = raw.decode("ascii")
                if not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
                    raise ValueError
                password = Secret(value)
            except Exception:
                raise LakePreparationError("credential_invalid") from None
            physical, self._guard = await _probe(self._db, ep, s, password)
            await self._current()
            await self._guard_current()
            return LakeMountMaterial(
                s.identity,
                s.intent,
                "server" if self._settings.role is Role.SERVER else "worker",
                ep.host,
                ep.hostaddr,
                ep.port,
                ep.database,
                password,
                ep.sslmode,
                ep.ca_pem,
                physical.system_identifier,
                physical.database_oid,
                physical.role_oid,
                physical.schema_oid,
                physical.schema_owner_oid,
                s.encrypted,
                s.expire_older_than,
                s.delete_older_than,
                s.data_inlining_row_limit,
                s.parquet_compression,
            )
        except BaseException:
            # No material/native ownership was delivered yet.
            await self.aclose(native_closed=True)
            raise

    async def _guard_current(self) -> None:
        if self._snapshot.intent == "initialize":
            if self._guard is None or not await self._guard.current():
                raise LakePreparationError("guard_lost")

    async def assert_current(self) -> None:
        if not self._taken:
            raise LakePreparationError("not_consumed")
        try:
            await self._guard_current()
            await self._current()
            await self._guard_current()
        except BaseException:
            # The consumer may still own native resources. Do not release
            # a surviving guard until the caller confirms native is closed.
            self._invalid = True
            raise

    async def aclose(self, *, native_closed: bool) -> None:
        if self._taken and native_closed is not True:
            raise LakePreparationError("native_close_unconfirmed")
        if self._guard is not None:
            await self._guard.release()
            self._guard = None
        self._closed = True


async def prepare_local_lake(
    db: Database,
    settings: Settings,
    tenant_id: UUID,
    *,
    intent: Intent,
    reserved_native_test: bool = False,
) -> PreparedLakeCatalog:
    if reserved_native_test is not True:
        raise LakePreparationError("disabled")
    if (
        not isinstance(tenant_id, UUID)
        or not isinstance(settings, Settings)
        or settings.tier != 2
        or settings.role not in (Role.SERVER, Role.WORKER)
        or intent not in ("initialize", "open")
        or (intent == "initialize" and settings.role is not Role.WORKER)
    ):
        raise LakePreparationError("invalid_request")
    endpoint = _endpoint(settings)
    identity = LakeCatalogIdentity(tenant_id)
    snapshot = await _read(db, settings, identity, intent)
    return PreparedLakeCatalog(db, settings, endpoint, snapshot)
