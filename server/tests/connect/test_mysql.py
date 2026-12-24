"""Driver preparation tests; no live MySQL service is claimed."""

from __future__ import annotations

import ipaddress
import time
from typing import Any

import pymysql
import pytest

from datafoundation.config import Secret
from datafoundation.connect import mysql
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.postgres import ProbeFailure
from datafoundation.connect.source import MySQLConfig


@pytest.mark.asyncio
@pytest.mark.req("06:C-43")
async def test_mysql_pinned_ssl_and_expiry() -> None:
    config = MySQLConfig(
        host="8.8.8.8", database="customer", username="reader", ssl_mode="required"
    )
    prepared = await mysql.prepare_mysql(config, EgressPolicy("saas"))
    assert str(prepared.target.ip) == "8.8.8.8"
    assert prepared.tls is not None and prepared.tls.verify_mode != 0
    expired = mysql.PreparedMySQL(config, prepared.target, prepared.tls, time.monotonic() - 1)
    result = mysql.run_mysql_probe(expired, Secret("synthetic"))
    assert result.category == "egress_blocked"
    with pytest.raises(ProbeFailure):
        mysql._tls(
            config.model_copy(update={"ssl_mode": "verify_identity"}),
            PinnedTarget("db.example.com", ipaddress.ip_address("8.8.8.8"), 3306),
        )


@pytest.mark.req("06:C-05")
def test_mysql_fixed_probe_driver_arguments_and_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    config = MySQLConfig(
        host="8.8.8.8", database="customer", username="reader", ssl_mode="required"
    )
    target = PinnedTarget(config.host, ipaddress.ip_address(config.host), config.port)
    prepared = mysql.PreparedMySQL(config, target, mysql._tls(config, target), time.monotonic() + 2)
    calls: list[str] = []

    class Cursor:
        def __enter__(self) -> Cursor:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def execute(self, statement: str, params: object = None) -> None:
            calls.append(statement)

        def fetchone(self) -> tuple[object, ...]:
            if calls[-1] == "SELECT 1, VERSION()":
                return (1, "8.4.0")
            if "SELECT TABLE_NAME" in calls[-1]:
                return ("orders", "BASE TABLE")
            return (0,)

    class Connection:
        def cursor(self) -> Cursor:
            return Cursor()

        def rollback(self) -> None:
            calls.append("rollback")

        def close(self) -> None:
            calls.append("close")

    def connect(**kwargs: Any) -> Connection:
        assert kwargs["host"] == "8.8.8.8"
        assert kwargs["local_infile"] is False and kwargs["autocommit"] is False
        assert kwargs["ssl"] is not None and kwargs["ssl_disabled"] is False
        return Connection()

    monkeypatch.setattr(pymysql, "connect", connect)
    result = mysql.run_mysql_probe(prepared, Secret("synthetic"))
    assert result.ok and not result.warnings
    assert "START TRANSACTION READ ONLY" in calls
    assert calls[-2:] == ["rollback", "close"]


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-43")
async def test_mysql_refuses_insecure_saas_and_maps_driver_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = MySQLConfig(
        host="8.8.8.8", database="customer", username="reader", ssl_mode="disabled"
    )
    with pytest.raises(ProbeFailure, match="tls_failed"):
        await mysql.prepare_mysql(config, EgressPolicy("saas"))
    prepared = await mysql.prepare_mysql(config, EgressPolicy("single"))
    assert prepared.tls is None

    def failed(**kwargs: Any) -> Any:
        raise pymysql.MySQLError(1045, "private synthetic")

    monkeypatch.setattr(pymysql, "connect", failed)
    result = mysql.run_mysql_probe(prepared, Secret("synthetic"))
    assert result.category == "auth_failed" and "private" not in repr(result)


@pytest.mark.parametrize(
    ("failure", "category"),
    [
        (pymysql.MySQLError(1049), "database_not_found"),
        (pymysql.MySQLError(1142), "permission_denied"),
        (pymysql.MySQLError(2003), "connect_refused"),
        (pymysql.MySQLError(2026), "tls_failed"),
        (TimeoutError(), "timeout"),
        (ValueError(), "unknown"),
    ],
)
def test_mysql_safe_error_classification(failure: Exception, category: str) -> None:
    assert mysql._category(failure) == category


@pytest.mark.security
@pytest.mark.req("06:C-44")
def test_mysql_marker_denied_and_cleanup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    config = MySQLConfig(
        host="8.8.8.8", database="customer", username="reader", ssl_mode="required"
    )
    target = PinnedTarget(config.host, ipaddress.ip_address(config.host), config.port)
    prepared = mysql.PreparedMySQL(config, target, mysql._tls(config, target), time.monotonic() + 2)

    class Cursor:
        call = ""

        def __enter__(self) -> Cursor:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def execute(self, statement: str) -> None:
            self.call = statement

        def fetchone(self) -> tuple[object, ...]:
            return (1, "8.4.0") if self.call == "SELECT 1, VERSION()" else (1,)

    class Connection:
        closed = False
        fail = False

        def cursor(self) -> Cursor:
            return Cursor()

        def rollback(self) -> None:
            if self.fail:
                raise RuntimeError("private")

        def close(self) -> None:
            self.closed = True
            if self.fail:
                raise RuntimeError("private")

    conn = Connection()
    monkeypatch.setattr(pymysql, "connect", lambda **kwargs: conn)
    result = mysql.run_mysql_probe(prepared, Secret("synthetic"))
    assert conn.closed and result.category == "egress_blocked"
    conn.fail = True
    result = mysql.run_mysql_probe(prepared, Secret("synthetic"))
    assert result.category == "unknown" and "private" not in repr(result)
