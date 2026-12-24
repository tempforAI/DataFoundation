"""Actual isolated PG16 probe. The dedicated runner creates the synthetic DBs."""

from __future__ import annotations

import ipaddress
import secrets
import uuid
from collections.abc import Callable, Iterator
from urllib.parse import urlsplit

import asyncpg
import pytest

from datafoundation.config import Secret
from datafoundation.connect import postgres
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.postgres import discover_postgres, probe_postgres
from datafoundation.connect.source import PostgresConfig, parse_database_config
from tests.support.metadb import run

pytestmark = pytest.mark.live


@pytest.fixture
def target(
    monkeypatch: pytest.MonkeyPatch, live_dsn: Callable[[str], str]
) -> Iterator[tuple[PostgresConfig, Secret, EgressPolicy, str, str]]:
    raw = live_dsn("pg16")
    url = urlsplit(raw)
    assert url.hostname == "127.0.0.1" and url.port
    tag = uuid.uuid4().hex
    customer, zens, own, reader = (f"customer_{tag}", f"zens_{tag}", f"own_{tag}", f"reader_{tag}")
    password = secrets.token_hex(24)

    async def setup() -> None:
        admin = await asyncpg.connect(raw)
        try:
            await admin.execute(f"CREATE ROLE {reader} LOGIN PASSWORD '{password}'")  # noqa: S608
            for database in (customer, zens, own):
                await admin.execute(f"CREATE DATABASE {database}")  # noqa: S608
        finally:
            await admin.close()
        for database, ddl in (
            (
                customer,
                "CREATE TABLE public.orders(id integer PRIMARY KEY, "
                "amount numeric(12,2), note text)",
            ),
            (zens, "CREATE TABLE public.ext_installations(id integer)"),
            (own, "CREATE SCHEMA df; CREATE TABLE df.df_schema_migrations(id integer)"),
        ):
            conn = await asyncpg.connect(raw, database=database)
            try:
                await conn.execute(ddl)
                await conn.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {reader}")  # noqa: S608
            finally:
                await conn.close()

    async def cleanup() -> None:
        admin = await asyncpg.connect(raw)
        try:
            for database in (customer, zens, own):
                await admin.execute(f"DROP DATABASE IF EXISTS {database}")  # noqa: S608
            await admin.execute(f"DROP ROLE IF EXISTS {reader}")  # noqa: S608
        finally:
            await admin.close()

    try:
        run(setup())
        config = parse_database_config(
            "postgresql",
            "single",
            {
                "host": url.hostname,
                "port": url.port,
                "database": customer,
                "username": reader,
                "sslmode": "disable",
            },
        )
        assert isinstance(config, PostgresConfig)

        async def synthetic_pin(policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
            # Test-only isolated loopback fixture. Production policy rejects it.
            assert host == url.hostname == "127.0.0.1" and port == url.port
            return PinnedTarget(host, ipaddress.ip_address(host), port)

        monkeypatch.setattr(postgres, "pin_target", synthetic_pin)
        yield config, Secret(password), EgressPolicy("single"), zens, own
    finally:
        run(cleanup())


@pytest.mark.asyncio
@pytest.mark.req("06:C-05")
async def test_real_readonly_metadata_probe(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
) -> None:
    config, password, policy, zens, own = target
    probed = await probe_postgres(config, password, policy)
    assert probed.ok and probed.category == "ok" and not probed.warnings
    assert probed.server_version.startswith("16.")
    discovered = await discover_postgres(config, password, policy)
    table = next(table for table in discovered.tables if table.name == "orders")
    assert [(c.name, c.logical_type) for c in table.columns] == [
        ("id", "integer"),
        ("amount", "decimal(12,2)"),
        ("note", "string"),
    ]
    wrong = await probe_postgres(config, Secret("wrong-synthetic"), policy)
    assert wrong.category == "auth_failed"
    assert not wrong.ok and "wrong-synthetic" not in repr(wrong)


@pytest.mark.asyncio
@pytest.mark.req("06:C-44")
async def test_real_main_program_signature_blocked(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
) -> None:
    config, password, policy, zens, own = target
    main = config.model_copy(update={"database": zens})
    result = await probe_postgres(main, password, policy)
    assert not result.ok and result.category == "egress_blocked"
    own_config = config.model_copy(update={"database": own})
    assert (await probe_postgres(own_config, password, policy)).category == "egress_blocked"


@pytest.mark.asyncio
@pytest.mark.req("06:C-05")
async def test_real_source_permissions_and_filters(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
) -> None:
    config, password, policy, _, _ = target
    missing_schema = config.model_copy(update={"schemas": ("missing_schema",)})
    result = await probe_postgres(missing_schema, password, policy)
    assert result.category == "permission_denied"
    missing_db = config.model_copy(update={"database": "does_not_exist"})
    assert (await probe_postgres(missing_db, password, policy)).category == "database_not_found"
    excluded = config.model_copy(update={"exclude_tables": ("public.orders",)})
    assert not (await discover_postgres(excluded, password, policy)).tables
