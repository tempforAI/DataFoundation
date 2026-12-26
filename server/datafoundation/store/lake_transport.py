"""Strict reserved numeric-loopback metadata transport; no production routing."""

from __future__ import annotations

import ipaddress
from typing import Literal, cast

import asyncpg

from datafoundation.config import Secret
from datafoundation.connect.egress import PinnedTarget
from datafoundation.connect.postgres_tls import configured_anchors, connect_verify_full
from datafoundation.connect.source import PostgresConfig


class LakeTransportUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("lake transport unavailable")


def _target(host: str, hostaddr: str, port: int) -> PinnedTarget:
    try:
        address = ipaddress.ip_address(hostaddr)
        if (
            not address.is_loopback
            or str(address) != host
            or type(port) is not int
            or not (1 <= port <= 65535)
        ):
            raise LakeTransportUnavailable()
        return PinnedTarget(host, address, port)
    except (ValueError, TypeError):
        raise LakeTransportUnavailable() from None


def reserved_tls_config(
    host: str, hostaddr: str, port: int, database: str, user: str, ca_pem: bytes
) -> tuple[PostgresConfig, PinnedTarget]:
    """Explicit configured CA anchors, exact IP SAN/pin; never ambient trust."""
    try:
        target = _target(host, hostaddr, port)
        if type(ca_pem) is not bytes or not 1 <= len(ca_pem) <= 65_536:
            raise LakeTransportUnavailable()
        config = PostgresConfig(
            host=host,
            port=port,
            database=database,
            username=user,
            sslmode="verify-full",
            sslrootcert_pem=ca_pem.decode("ascii"),
            connect_timeout_seconds=5,
        )
        anchors = configured_anchors(config)
        if not anchors:
            raise LakeTransportUnavailable()
        return config, target
    except Exception:
        raise LakeTransportUnavailable() from None


async def connect_reserved_lake(
    *,
    host: str,
    hostaddr: str,
    port: int,
    database: str,
    user: str,
    password: Secret,
    sslmode: Literal["disable", "verify-full"],
    ca_pem: bytes | None,
    application: str,
) -> asyncpg.Connection:
    """Use the proven pre-auth anchor checker for any TLS role connection.

    Plaintext survives only the existing explicitly selected isolated test
    branch. A TLS failure never falls back to plaintext or another endpoint.
    Numeric IP certificate identity does not claim a DNS SNI capability.
    """
    try:
        target = _target(host, hostaddr, port)
        server_settings = {"application_name": application}
        if sslmode == "verify-full" and ca_pem is not None:
            config, target = reserved_tls_config(host, hostaddr, port, database, user, ca_pem)
            return cast(
                asyncpg.Connection,
                await connect_verify_full(
                    config,
                    target,
                    password,
                    statement_timeout=5,
                    server_settings=server_settings,
                ),
            )
        if sslmode != "disable" or ca_pem is not None:
            raise LakeTransportUnavailable()
        return await asyncpg.connect(
            host=str(target.ip),
            port=target.port,
            database=database,
            user=user,
            password=password.reveal(),
            ssl=False,
            timeout=5,
            command_timeout=5,
            server_settings=server_settings,
        )
    except Exception:
        raise LakeTransportUnavailable() from None
