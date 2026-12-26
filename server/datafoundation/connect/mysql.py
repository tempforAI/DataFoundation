"""MySQL read-only probe preparation using PyMySQL (MIT).

The synchronous driver operation is intended for a bounded connector worker,
not the event loop. No source mount or SQL action is enabled here.
"""

from __future__ import annotations

import ssl
import time
from dataclasses import dataclass
from typing import Any

import pymysql

from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.config import Secret

from .egress import EgressPolicy, PinnedTarget, pin_target
from .postgres import ProbeFailure, ProbeResult
from .source import MySQLConfig


def _tls(config: MySQLConfig, target: PinnedTarget) -> ssl.SSLContext | None:
    if config.ssl_mode == "disabled":
        return None
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if config.ssl_ca_pem:
        context.load_verify_locations(cadata=config.ssl_ca_pem)
    if config.ssl_mode == "verify_identity":
        if target.host != str(target.ip):
            raise ProbeFailure("tls_failed")
        context.check_hostname = True
    else:
        # Explicit SSLContext makes the locked driver REQUIRE TLS instead of
        # preferred fallback. For hostname identity, do not downgrade.
        context.check_hostname = False
    return context


@dataclass(frozen=True)
class PreparedMySQL:
    """Internal, trusted and short-lived result of egress validation."""

    config: MySQLConfig
    target: PinnedTarget
    tls: ssl.SSLContext | None
    expires_at: float


async def prepare_mysql(config: MySQLConfig, policy: EgressPolicy) -> PreparedMySQL:
    if policy.mode == "saas" and config.ssl_mode in ("disabled", "preferred"):
        raise ProbeFailure("tls_failed")
    target = await pin_target(policy, config.host, config.port)
    return PreparedMySQL(config, target, _tls(config, target), time.monotonic() + 3)


def _category(exc: Exception) -> str:
    if isinstance(exc, ProbeFailure):
        return exc.category
    if isinstance(exc, ssl.SSLError):
        return "tls_failed"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, pymysql.MySQLError) and exc.args:
        return {
            1045: "auth_failed",
            1049: "database_not_found",
            1044: "permission_denied",
            1142: "permission_denied",
            2003: "connect_refused",
            2026: "tls_failed",
        }.get(exc.args[0], "unknown")
    return "unknown"


def run_mysql_probe(
    prepared: PreparedMySQL,
    password: Secret,
    *,
    allow_actions: bool = False,
    clock: Clock = SYSTEM_CLOCK,
) -> ProbeResult:
    """Run in a bounded connector worker with only fixed system metadata SQL."""
    start = time.monotonic()
    conn: Any = None
    category = "ok"
    version = ""
    warnings: tuple[str, ...] = ()
    try:
        if start >= prepared.expires_at:
            raise ProbeFailure("egress_blocked")
        config = prepared.config
        conn = pymysql.connect(
            host=str(prepared.target.ip),
            port=prepared.target.port,
            database=config.database,
            user=config.username,
            password=password.reveal(),
            charset="utf8mb4",
            connect_timeout=min(10, config.connect_timeout_seconds),
            read_timeout=5,
            write_timeout=5,
            autocommit=False,
            local_infile=False,
            ssl=prepared.tls,
            ssl_disabled=prepared.tls is None,
        )
        with conn.cursor() as cursor:
            cursor.execute("SET SESSION MAX_EXECUTION_TIME=5000")
            cursor.execute("START TRANSACTION READ ONLY")
            cursor.execute("SELECT 1, VERSION()")
            row = cursor.fetchone()
            if not row or row[0] != 1:
                raise ProbeFailure("protocol_error")
            version = str(row[1])[:128]
            cursor.execute(
                """SELECT EXISTS(SELECT 1 FROM information_schema.TABLES
                    WHERE TABLE_SCHEMA NOT IN ('information_schema','mysql',
                                              'performance_schema','sys')
                    AND (TABLE_NAME IN ('ext_installations','agent_turns','record_history',
                                        'schema_migrations','df_schema_migrations')))""",
            )
            internal = cursor.fetchone()
            if not internal or internal[0]:
                raise ProbeFailure("egress_blocked")
            cursor.execute(
                """SELECT TABLE_NAME, TABLE_TYPE
                     FROM information_schema.TABLES
                    WHERE TABLE_SCHEMA=%s
                    ORDER BY TABLE_NAME LIMIT 1""",
                (config.database,),
            )
            if cursor.fetchone() is None:
                raise ProbeFailure("permission_denied")
            if not allow_actions:
                cursor.execute(
                    """SELECT EXISTS (
                        SELECT 1 FROM information_schema.SCHEMA_PRIVILEGES
                         WHERE TABLE_SCHEMA=%s
                           AND PRIVILEGE_TYPE IN ('INSERT','UPDATE','DELETE')
                     ) OR EXISTS (
                        SELECT 1 FROM information_schema.TABLE_PRIVILEGES
                         WHERE TABLE_SCHEMA=%s
                           AND PRIVILEGE_TYPE IN ('INSERT','UPDATE','DELETE')
                     )""",
                    (config.database, config.database),
                )
                writable = cursor.fetchone()
                if writable and writable[0]:
                    warnings = ("account_not_read_only",)
    except Exception as exc:
        category = _category(exc)
        version = ""
        warnings = ()
    finally:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                category = "unknown"
                version = ""
                warnings = ()
            finally:
                try:
                    conn.close()
                except Exception:
                    category = "unknown"
                    version = ""
                    warnings = ()
    return ProbeResult(
        category == "ok",
        category,
        warnings,
        version,
        int((time.monotonic() - start) * 1000),
        clock.now(),
    )
