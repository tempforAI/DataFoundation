"""Synthetic driver error and read-only boundary tests (not live TLS)."""

from __future__ import annotations

import asyncio
import ssl
from typing import Any

import pytest

from datafoundation.config import Secret
from datafoundation.connect import postgres
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.source import PostgresConfig


def config(mode: str = "require") -> PostgresConfig:
    return PostgresConfig(
        host="8.8.8.8",
        database="customer",
        username="reader",
        sslmode=mode,  # type: ignore[arg-type]
    )


@pytest.mark.security
@pytest.mark.req("06:C-43")
def test_pinned_tls_and_type_mapping() -> None:
    tls = postgres._tls(config(), "db.example.com", "8.8.8.8")
    assert isinstance(tls, ssl.SSLContext) and tls.verify_mode == ssl.CERT_REQUIRED
    assert not tls.check_hostname
    with pytest.raises(postgres.ProbeFailure, match="tls_failed"):
        postgres._tls(config("verify-full"), "db.example.com", "8.8.8.8")
    verified = postgres._tls(config("verify-full"), "8.8.8.8", "8.8.8.8")
    assert isinstance(verified, ssl.SSLContext) and verified.check_hostname
    assert postgres._logical("numeric", "numeric", 39, 0) == "unknown"
    assert postgres._logical("ARRAY", "_text", None, None) == "json"
    assert postgres._logical("double precision", "float8", None, None) == "float"
    assert postgres._logical("uuid", "uuid", None, None) == "uuid"


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-05")
async def test_bounds_and_safe_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("private synthetic password")

    monkeypatch.setattr("datafoundation.connect.postgres.asyncpg.connect", fails)
    result = await postgres.probe_postgres(config(), Secret("synthetic"), EgressPolicy("single"))
    assert result.category == "connect_timeout" and not result.ok
    assert "private" not in repr(result)
    result = await postgres.probe_postgres(
        config("disable"), Secret("synthetic"), EgressPolicy("saas")
    )
    assert result.category == "tls_failed"
    with pytest.raises(postgres.ProbeFailure, match="connect_timeout"):
        await postgres.discover_postgres(config(), Secret("synthetic"), EgressPolicy("single"))


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-43")
async def test_native_close_fallback_and_cancel() -> None:
    class Conn:
        terminated = False

        async def close(self, timeout: int) -> None:
            assert timeout == 1
            raise RuntimeError()

        def terminate(self) -> None:
            self.terminated = True

    conn = Conn()
    await postgres._close(conn)
    assert conn.terminated

    class Cancel(Conn):
        async def close(self, timeout: int) -> None:
            raise asyncio.CancelledError()

    cancel = Cancel()
    with pytest.raises(asyncio.CancelledError):
        await postgres._close(cancel)
    assert cancel.terminated


@pytest.mark.parametrize(
    ("exception", "category"),
    [
        (ssl.SSLError("private"), "tls_failed"),
        (ConnectionRefusedError(), "connect_refused"),
        (TimeoutError(), "timeout"),
        (ValueError("private"), "unknown"),
    ],
)
def test_error_classifier(exception: Exception, category: str) -> None:
    assert postgres._category(exception) == category


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-05")
async def test_pinned_native_driver_readonly_metadata_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    calls: list[str] = []

    class Connection:
        internal = False
        migration_mode = ""
        server = 160002
        table_count = 1
        closed = False
        writable = False

        @asynccontextmanager
        async def transaction(
            self, *, readonly: bool = True, isolation: str | None = None
        ) -> AsyncIterator[None]:
            assert readonly
            calls.append("begin")
            try:
                yield
            finally:
                calls.append("end")

        async def fetchval(self, sql: str, *args: object) -> object:
            calls.append(sql)
            if sql == "SELECT 1":
                return 1
            if sql == "SHOW server_version_num":
                return self.server
            if sql == "SHOW server_version":
                return "16.2"
            if "pg_catalog.pg_class" in sql:
                assert args[1] == list(postgres._SIGNATURES)
                return self.internal
            if "schema_migrations" in sql:
                assert '"odd""schema"."schema_migrations"' in sql
                return self.migration_mode == "signature"
            raise AssertionError(sql)

        async def fetch(self, sql: str, *args: object) -> list[dict[str, object]]:
            calls.append(sql)
            if "c.relname='schema_migrations'" in sql:
                if not self.migration_mode:
                    return []
                return [
                    {
                        "nspname": 'odd"schema',
                        "relkind": "v" if self.migration_mode == "view" else "r",
                        "readable": self.migration_mode != "no_permission",
                        "safe_version": True,
                    }
                ]
            if sql in (postgres._TABLE_SQL, postgres._DISCOVERY_TABLE_SQL):
                assert args == (["public"],)
                return [
                    {
                        "schema": "public",
                        "name": f"orders_{i}",
                        "kind": "r",
                        "writable": self.writable,
                        "comment": "orders",
                        "row_estimate": 2,
                        "bytes_estimate": 8192,
                    }
                    for i in range(self.table_count)
                ]
            if sql == postgres._PK_SQL:
                return [{"name": "id"}]
            if sql == postgres._COLUMN_SQL:
                assert args[0] == "public" and str(args[1]).startswith("orders_")
                return [
                    {
                        "column_name": "id",
                        "ordinal_position": 1,
                        "data_type": "integer",
                        "udt_name": "int4",
                        "numeric_precision": 32,
                        "numeric_scale": 0,
                        "is_nullable": "NO",
                        "comment": "primary identifier",
                    }
                ]
            raise AssertionError(sql)

        async def close(self, timeout: int) -> None:
            assert timeout == 1
            self.closed = True

        def is_closed(self) -> bool:
            return self.closed

    conn = Connection()

    async def connect(**kwargs: Any) -> Connection:
        assert kwargs["host"] == "8.8.8.8" and kwargs["database"] == "customer"
        assert kwargs["ssl"] is False and kwargs["password"] == password.reveal()
        assert kwargs["server_settings"]["default_transaction_read_only"] == "on"
        assert kwargs["server_settings"]["search_path"] == "pg_catalog"
        assert kwargs["command_timeout"] in (5, 30)
        conn.closed = False
        return conn

    monkeypatch.setattr("datafoundation.connect.postgres.asyncpg.connect", connect)
    cfg = config("disable")
    policy = EgressPolicy("single")
    password = Secret("synthetic")
    result = await postgres.probe_postgres(cfg, password, policy)
    assert result.ok and result.server_version == "16.2" and conn.closed
    conn.writable = True
    assert (await postgres.probe_postgres(cfg, password, policy)).warnings == (
        "account_not_read_only",
    )
    assert not (await postgres.probe_postgres(cfg, password, policy, allow_actions=True)).warnings
    discovered = await postgres.discover_postgres(cfg, password, policy)
    assert discovered.tables[0].columns[0].logical_type == "integer"
    assert discovered.tables[0].primary_key == ("id",)
    assert discovered.tables[0].columns[0].comment == "primary identifier"
    assert discovered.tables[0].row_estimate == 2
    assert discovered.tables[0].bytes_estimate == 8192
    assert conn.closed and not discovered.truncated
    conn.table_count = 5001
    filtered = cfg.model_copy(update={"include_tables": ("orders_0",)})
    discovery = await postgres.discover_postgres(filtered, password, policy)
    assert discovery.truncated and len(discovery.tables) == 1
    conn.table_count = 0
    assert (await postgres.probe_postgres(cfg, password, policy)).category == "permission_denied"
    conn.table_count = 1
    conn.internal = True
    assert (await postgres.probe_postgres(cfg, password, policy)).category == "egress_blocked"
    conn.internal = False
    for mode in ("signature", "view", "no_permission"):
        conn.migration_mode = mode
        assert (await postgres.probe_postgres(cfg, password, policy)).category == "egress_blocked"
    conn.migration_mode = "benign"
    assert (await postgres.probe_postgres(cfg, password, policy)).ok
    conn.server = 110000
    assert (await postgres.probe_postgres(cfg, password, policy)).category == "protocol_error"
    assert conn.closed and calls.count("begin") == calls.count("end")
