from __future__ import annotations

import base64
import ipaddress
from uuid import UUID

import pytest

from datafoundation.config import Secret
from datafoundation.connect.credentials import seal_password, unseal_password
from datafoundation.connect.egress import EgressDenied, EgressPolicy, Rule, canonical, pin_target
from datafoundation.connect.source import (
    DatabaseSource,
    MySQLConfig,
    PostgresConfig,
    SourceValidationError,
    database_password,
    normalize_host,
    parse_database_config,
)
from datafoundation.store.sealing import DecryptError
from tests.support.source_epoch import synthetic_ring

BASE = {"host": "db.example.com", "database": "sales", "username": "reader"}


@pytest.mark.req("06:C-01")
def test_typed_config_strict_and_no_credentials() -> None:
    pg = parse_database_config("postgresql", "saas", BASE)
    assert isinstance(pg, PostgresConfig)
    assert pg.port == 5432 and pg.sslmode == "require"
    mysql = parse_database_config("mysql", "single", BASE)
    assert isinstance(mysql, MySQLConfig)
    assert mysql.port == 3306 and mysql.ssl_mode == "preferred"
    DatabaseSource("source_a", "客户库", "postgresql", pg)
    for extras in (
        {"port": "5432"},
        {"password": "secret-probe"},
        {"sslmode": "disable"},
        {"host": "http://bad"},
    ):
        with pytest.raises(SourceValidationError) as info:
            parse_database_config("postgresql", "saas", {**BASE, **extras})
        assert "secret-probe" not in str(info.value)
    with pytest.raises(SourceValidationError):
        DatabaseSource("zens", "客户库", "postgresql", pg)


@pytest.mark.req("06:C-43")
@pytest.mark.security
def test_credential_aad_prevents_tenant_source_and_version_replay() -> None:
    master = Secret(base64.b64encode(b"x" * 32).decode())
    password = database_password({"password": "synthetic-credential"})
    tenant, source = UUID(int=1), UUID(int=2)
    sealed = seal_password(synthetic_ring(master), tenant, source, 1, password)
    assert b"synthetic-credential" not in sealed.ciphertext
    assert (
        unseal_password(synthetic_ring(master), tenant, source, 1, sealed).reveal()
        == password.reveal()
    )
    for args in ((UUID(int=3), source, 1), (tenant, UUID(int=4), 1), (tenant, source, 2)):
        with pytest.raises(DecryptError, match="credential unavailable"):
            unseal_password(synthetic_ring(master), *args, sealed)
    assert "synthetic-credential" not in repr(password)


@pytest.mark.req("06:C-43")
@pytest.mark.security
def test_mixed_dns_and_hard_protected_addresses() -> None:
    public = ipaddress.ip_address("8.8.8.8")
    private = ipaddress.ip_address("10.1.2.3")
    policy = EgressPolicy("saas")
    assert policy.validate("db.example.com", 5432, (public,)) == (public,)
    with pytest.raises(EgressDenied):
        policy.validate("db.example.com", 5432, (public, private))
    explicit = EgressPolicy("single", allow=(Rule.parse("db.example.com"),))
    assert explicit.validate("db.example.com", 5432, (private,)) == (private,)
    for value in ("169.254.169.254", "::ffff:169.254.169.254", "64:ff9b::a9fe:a9fe"):
        with pytest.raises(EgressDenied):
            explicit.validate("db.example.com", 5432, (ipaddress.ip_address(value),))
    with pytest.raises(EgressDenied):
        explicit.validate("db.example.com", 8700, (public,))
    with pytest.raises(EgressDenied):
        explicit.validate("db.example.com", 5432, (private,), protected_ips=frozenset({private}))
    assert str(canonical(ipaddress.ip_address("::ffff:192.0.2.1"))) == "192.0.2.1"


@pytest.mark.asyncio
@pytest.mark.req("06:C-43")
@pytest.mark.security
async def test_pin_literal_and_restriction() -> None:
    policy = EgressPolicy("single", allow=(Rule.parse("127.0.0.0/8"),))
    with pytest.raises(EgressDenied):
        await pin_target(policy, "127.0.0.1", 5432)
    target = await pin_target(policy, "8.8.8.8", 5432)
    assert str(target.ip) == target.host == "8.8.8.8"
    restricted = EgressPolicy("single", restrict=(Rule.parse("10.0.0.0/8"),))
    with pytest.raises(EgressDenied):
        await pin_target(restricted, "8.8.8.8", 5432)
    for value in ("127.1", "0x7f000001", "https://host", "host:5432"):
        with pytest.raises(SourceValidationError):
            normalize_host(value)


@pytest.mark.req("06:C-43")
@pytest.mark.security
def test_settings_protect_both_metadata_endpoints() -> None:
    from datafoundation.config import Role, Settings
    from datafoundation.connect.egress import policy_from_settings

    settings = Settings(
        Role.SERVER,
        {
            "DF_DEPLOY_MODE": "single",
            "DF_DB_URL": Secret("postgresql://runtime:synthetic@meta.example:5432/db"),
            "DF_DB_ADMIN_URL": Secret("postgresql://admin:synthetic@meta-admin.example:5433/db"),
            "DF_EGRESS_ALLOW": ("10.9.0.0/16",),
        },
    )
    policy = policy_from_settings(settings)
    for host, port in (("meta.example", 5432), ("meta-admin.example", 5433)):
        with pytest.raises(EgressDenied):
            policy.validate(host, port, (ipaddress.ip_address("10.9.0.1"),))
    assert policy.validate("customer.example", 5432, (ipaddress.ip_address("10.9.0.2"),))


@pytest.mark.asyncio
@pytest.mark.req("06:C-43")
@pytest.mark.security
async def test_actual_dns_boundary_checks_all_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import socket

    loop = asyncio.get_running_loop()
    queries: list[str] = []

    async def getaddrinfo(host: str, port: int, **kwargs: object) -> list[tuple[object, ...]]:
        queries.append(host)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", port, 0, 0)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)
    with pytest.raises(EgressDenied):
        await pin_target(
            EgressPolicy("single", allow=(Rule.parse("db.example.com"),)), "db.example.com", 5432
        )
    assert queries == ["db.example.com"]


@pytest.mark.req("06:C-01")
def test_sqlserver_and_mysql_config_enforce_mode() -> None:
    from datafoundation.connect.source import SQLServerConfig

    assert isinstance(parse_database_config("sqlserver", "single", BASE), SQLServerConfig)
    for kind, config in (
        ("sqlserver", {"instance_name": "TEST"}),
        ("sqlserver", {"trust_server_certificate": True}),
        ("mysql", {"ssl_mode": "disabled"}),
        ("mysql", {"source_time_zone": "not/a_timezone"}),
        ("postgresql", {"schemas": ["public", "public"]}),
        ("postgresql", {"sslrootcert_pem": "invalid cert"}),
    ):
        with pytest.raises(SourceValidationError):
            parse_database_config(kind, "saas", {**BASE, **config})  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-43")
async def test_protected_alias_and_failed_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import socket

    loop = asyncio.get_running_loop()

    async def resolver(host: str, port: int, **kwargs: object) -> list[tuple[object, ...]]:
        if host == "offline.example":
            raise OSError("synthetic")
        if host == "empty.example":
            return []
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    monkeypatch.setattr(loop, "getaddrinfo", resolver)
    policy = EgressPolicy("single", protected_endpoints=(("meta.example", 5432),))
    with pytest.raises(EgressDenied, match="protected"):
        await pin_target(policy, "alias.example", 5432)
    for name in ("offline.example", "empty.example"):
        with pytest.raises(EgressDenied, match="dns_failed"):
            await pin_target(EgressPolicy("single"), name, 5432)
    explicitly_allowed = EgressPolicy("single", allow=(Rule.parse("db.example.com"),))
    for address in ("224.0.0.1", "ff02::1", "2002:7f00:1::1", "fe80::1%eth0"):
        with pytest.raises(EgressDenied):
            explicitly_allowed.validate("db.example.com", 5432, (ipaddress.ip_address(address),))
