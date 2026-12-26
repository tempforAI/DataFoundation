"""Actual PG repository/HTTP credential writes and remote epoch-race refusal."""

from __future__ import annotations

import asyncio
import ipaddress
from uuid import uuid4

import pytest

from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import file_http_source
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.file_http_source import FileHttpSources, SourceDefinition, _load_slots
from datafoundation.connect.http import transport
from datafoundation.connect.repository import (
    SourceConflict,
    create_database_source,
    load_password,
    replace_password,
)
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.store import Database
from datafoundation.store.key_epoch import canary_name
from datafoundation.store.sealing import CANARY_PLAINTEXT, DecryptError, platform_aad, seal
from datafoundation.tenancy.principal import resolve_session
from tests.live.store.test_key_epoch_db_live import _transition
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


async def _prepared(meta: MetaDb, old: Secret, new: Secret) -> None:
    for epoch, key in ((1, old), (2, new)):
        envelope = seal(key, CANARY_PLAINTEXT, platform_aad(canary_name(epoch), 1), epoch)
        await meta.owner_fetch(
            """INSERT INTO df.key_epoch_canaries
               (kek_id,version,wrapped_dek,dek_nonce,nonce,ciphertext)
               VALUES($1,1,$2,$3,$4,$5) RETURNING kek_id""",
            epoch,
            envelope.wrapped_dek,
            envelope.dek_nonce,
            envelope.nonce,
            envelope.ciphertext,
        )
    await _transition(meta, "stable", 1, None, 2)
    await _transition(meta, "prepared", 1, 2, 3)


def test_real_db_source_and_http_slot_epoch_selection(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body(db: Database) -> None:
        old, new = Secret(random_key()), Secret(random_key())
        await initialize_source_epoch(db, old)
        tenant, other = await new_tenant(db), await new_tenant(db)
        member = await new_member(db, tenant, identity="owner")
        principal = await resolve_session(db, member.token)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            source = await create_database_source(
                tx,
                tenant,
                uuid4(),
                DatabaseSource(
                    "database",
                    "Database",
                    "postgresql",
                    PostgresConfig(
                        host="fixture.test", database="orders", username="reader", sslmode="require"
                    ),
                ),
                old,
                Secret("synthetic-old-db"),
            )

        env = base_env(
            db_url=migrated_db.app_dsn,
            admin_url=migrated_db.owner_dsn,
            DF_MASTER_KEY=old.reveal(),
        )
        old_settings = load_settings(env, Role.SERVER)
        new_settings = load_settings(
            env | {"DF_MASTER_KEY": new.reveal(), "DF_MASTER_KEY_PREVIOUS": old.reveal()},
            Role.SERVER,
        )
        config = {
            "spec_version": 1,
            "base_url": "http://fixture.test:8080",
            "auth": {"type": "bearer", "secret": "token"},
            "test_endpoint": "read",
            "read_endpoints": [{"key": "read", "name": "Read", "method": "GET", "path": "/orders"}],
        }

        async def pin(policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
            assert host == "fixture.test" and port == 8080
            return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), port)

        monkeypatch.setattr(file_http_source, "pin_target", pin)
        http = await FileHttpSources(db, old_settings).create(
            principal,
            SourceDefinition("http", "HTTP", "http_api", config),
            {"token": Secret("synthetic-old-http")},
        )
        await _prepared(migrated_db, old, new)
        # Standby cannot write with a previous authenticated key.
        with pytest.raises(SourceConflict):
            await FileHttpSources(db, new_settings).replace_http_slots(
                principal, http.id, 1, {"token": Secret("standby")}
            )
        await _transition(migrated_db, "rewrapping", 2, 1, 4)
        async with db.in_tenant(tenant) as tx:
            with pytest.raises(DecryptError):
                await load_password(tx, tenant, source, 1, old)
            assert (
                await load_password(tx, tenant, source, 1, new, previous=old)
            ).reveal() == "synthetic-old-db"
            assert (await _load_slots(tx, tenant, http.id, 1, new, config, previous=old))[
                "token"
            ].reveal() == "synthetic-old-http"
            assert (
                await replace_password(
                    tx, tenant, source, 1, new, Secret("synthetic-new-db"), previous=old
                )
                == 2
            )
        with pytest.raises(SourceConflict):
            await FileHttpSources(db, old_settings).replace_http_slots(
                principal, http.id, 1, {"token": Secret("stale")}
            )
        updated = await FileHttpSources(db, new_settings).replace_http_slots(
            principal, http.id, 1, {"token": Secret("synthetic-new-http")}
        )
        assert updated.config_version == 2
        async with db.in_tenant(tenant) as tx:
            rows = await tx.fetch(
                "SELECT owner_id,version,kek_id FROM df.sealed_secrets ORDER BY owner_id"
            )
            assert {(x["owner_id"], x["version"], x["kek_id"]) for x in rows} == {
                (source, 2, 2),
                (http.id, 2, 2),
            }
            assert (
                await load_password(tx, tenant, source, 2, new, previous=old)
            ).reveal() == "synthetic-new-db"
            assert (await _load_slots(tx, tenant, http.id, 2, new, config, previous=old))[
                "token"
            ].reveal() == "synthetic-new-http"
        async with db.in_tenant(other) as tx:
            with pytest.raises(SourceConflict):
                await load_password(tx, tenant, source, 2, new, previous=old)

    run(with_db(migrated_db, body))


def test_actual_http_epoch_change_mid_response_no_retry_or_success(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body(db: Database) -> None:
        old, new = Secret(random_key()), Secret(random_key())
        await initialize_source_epoch(db, old)
        tenant = await new_tenant(db)
        member = await new_member(db, tenant, identity="owner")
        principal = await resolve_session(db, member.token)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        settings = load_settings(
            base_env(
                db_url=migrated_db.app_dsn,
                admin_url=migrated_db.owner_dsn,
                DF_MASTER_KEY=old.reveal(),
            ),
            Role.SERVER,
        )
        hits = 0

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal hits
            try:
                await reader.readuntil(b"\r\n\r\n")
                hits += 1
                await _transition(migrated_db, "rewrapping", 2, 1, 4)
                writer.write(
                    b"HTTP/1.1 503 Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def pin(policy: EgressPolicy, host: str, desired: int) -> PinnedTarget:
            assert host == "fixture.test" and desired == port
            return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), desired)

        monkeypatch.setattr(file_http_source, "pin_target", pin)
        monkeypatch.setattr(transport, "pin_target", pin)
        async with server:
            service = FileHttpSources(db, settings)
            cfg = {
                "spec_version": 1,
                "base_url": f"http://fixture.test:{port}",
                "auth": {"type": "bearer", "secret": "token"},
                "test_endpoint": "read",
                "retry": {"max_attempts": 3, "retry_on_status": [503], "backoff_initial_ms": 200},
                "read_endpoints": [
                    {"key": "read", "name": "Read", "method": "GET", "path": "/orders"}
                ],
            }
            source = await service.create(
                principal,
                SourceDefinition("orders", "Orders", "http_api", cfg),
                {"token": Secret("fixture-token")},
            )
            await _prepared(migrated_db, old, new)
            with pytest.raises(SourceConflict):
                await service.test_http(principal, source.id)
            assert hits == 1
            async with db.in_tenant(tenant) as tx:
                row = await tx.fetchrow(
                    "SELECT connectivity_status FROM df.sources WHERE id=$1", source.id
                )
                assert row is not None and row["connectivity_status"] != "ok"
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.audit_log WHERE action='source.test' "
                        "AND target_id=$1",
                        str(source.id),
                    )
                    == 0
                )

    run(with_db(migrated_db, body))
