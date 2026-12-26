"""Exact native lake PostgreSQL peer/session attestation in the store layer."""

from __future__ import annotations

import re

import asyncpg

from .lake_prepare import LakeMountMaterial
from .lake_transport import connect_reserved_lake

_APP_NAME = re.compile(r"df-lake-c-[0-9a-f]{32}")
_POOL_LIMIT = 2


class LakePeerUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("lake peer unavailable")


class LakePeerCleanupUnconfirmed(RuntimeError):
    pass


async def attest_native_peer(
    material: LakeMountMaterial,
    application: str | None,
    data_path: str,
    expected_options: dict[str, str],
    *,
    closed: bool = False,
) -> None:
    """Live same-role PostgreSQL witness of actual native scanner sessions.

    The numeric endpoint and random application_name are fixed before attach.
    At least one real scanner session, and every matching session visible to
    that same login, must be on the exact proved database/role/local client.
    This is not a claim about production TLS or a hidden alias's queryability.
    """
    m = material
    conn: asyncpg.Connection | None = None
    try:
        conn = await connect_reserved_lake(
            host=m.host,
            hostaddr=m.hostaddr,
            port=m.port,
            database=m.database,
            user=m.identity.db_role,
            password=m.password,
            sslmode=m.sslmode,
            ca_pem=m.ca_pem,
            application="df-lake-c-attest",
        )
        async with conn.transaction(readonly=True):
            row = await conn.fetchrow(
                """SELECT c.system_identifier,d.oid::bigint AS database_oid,
                          u.oid::bigint AS role_oid,n.oid::bigint AS schema_oid,
                          n.nspowner::bigint AS schema_owner_oid,
                          current_user=session_user AS direct_login,
                          pg_catalog.host(pg_catalog.inet_server_addr()) AS address,
                          pg_catalog.inet_server_port() AS port,
                          (SELECT ssl FROM pg_catalog.pg_stat_ssl
                           WHERE pid=pg_catalog.pg_backend_pid()) AS tls,
                          (SELECT version FROM pg_catalog.pg_stat_ssl
                           WHERE pid=pg_catalog.pg_backend_pid()) AS tls_version
                   FROM pg_catalog.pg_control_system() c
                   CROSS JOIN pg_catalog.pg_database d
                   CROSS JOIN pg_catalog.pg_roles u
                   CROSS JOIN pg_catalog.pg_namespace n
                   WHERE d.datname=pg_catalog.current_database()
                     AND u.rolname=current_user AND u.rolname=$1 AND n.nspname=$2""",
                m.identity.db_role,
                m.identity.metadata_schema,
            )
            if (
                row is None
                or tuple(row.values())[:8]
                != (
                    m.system_identifier,
                    m.database_oid,
                    m.role_oid,
                    m.schema_oid,
                    m.schema_owner_oid,
                    True,
                    m.hostaddr,
                    m.port,
                )
                or row["tls"] is not (m.sslmode == "verify-full")
                or (m.sslmode == "verify-full" and row["tls_version"] not in ("TLSv1.2", "TLSv1.3"))
            ):
                raise LakePeerUnavailable()
            if application is not None:
                if not _APP_NAME.fullmatch(application):
                    raise LakePeerUnavailable()
                peer = await conn.fetchrow(
                    """SELECT count(*) AS n,coalesce(bool_and(coalesce(
                         a.datid=$2::oid AND a.usesysid=$3::oid AND a.datname=$4
                         AND a.usename=$5 AND pg_catalog.host(a.client_addr)=$6
                         AND a.backend_type='client backend'
                         AND s.pid IS NOT NULL AND s.ssl=$7
                         AND (NOT $7 OR s.version IN ('TLSv1.2','TLSv1.3')),
                         false)),false) AS same
                       FROM pg_catalog.pg_stat_activity a
                       LEFT JOIN pg_catalog.pg_stat_ssl s ON s.pid=a.pid
                       WHERE a.application_name=$1""",
                    application,
                    m.database_oid,
                    m.role_oid,
                    m.database,
                    m.identity.db_role,
                    m.hostaddr,
                    m.sslmode == "verify-full",
                )
                if peer is None or type(peer["n"]) is not int:
                    raise LakePeerUnavailable()
                if closed:
                    if peer["n"] != 0:
                        raise LakePeerCleanupUnconfirmed("lake native sessions remain")
                    return
                if not 1 <= peer["n"] <= _POOL_LIMIT or peer["same"] is not True:
                    raise LakePeerUnavailable()
            table = await conn.fetchval(
                """SELECT count(*) FROM pg_catalog.pg_class c
                   JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                   WHERE n.oid=$1::oid AND c.relname='ducklake_metadata'
                     AND c.relkind='r' AND c.relowner=$2::oid""",
                m.schema_oid,
                m.role_oid,
            )
            if table != 1:
                raise LakePeerUnavailable()
            # Schema derives only from canonical tenant UUID, never a request.
            schema = '"' + m.identity.metadata_schema + '"'
            expected = {
                "version": "1.1",
                "encrypted": "false",
                "data_path": data_path,
                **expected_options,
            }
            rows = await conn.fetch(
                f"SELECT key,value FROM {schema}.ducklake_metadata WHERE key=ANY($1::text[])",  # noqa: S608
                list(expected),
            )
            if len(rows) != len(expected) or {r["key"]: r["value"] for r in rows} != expected:
                raise LakePeerUnavailable()
    except LakePeerCleanupUnconfirmed:
        raise
    except Exception:
        if closed:
            raise LakePeerCleanupUnconfirmed("lake native close unconfirmed") from None
        raise LakePeerUnavailable() from None
    finally:
        if conn is not None:
            try:
                await conn.close(timeout=2)
            except Exception:
                try:
                    conn.terminate()
                except Exception:
                    raise LakePeerCleanupUnconfirmed("lake peer cleanup unconfirmed") from None
            if not conn.is_closed():
                raise LakePeerCleanupUnconfirmed("lake peer cleanup unconfirmed")
