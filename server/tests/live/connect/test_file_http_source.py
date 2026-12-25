from __future__ import annotations

import asyncio
import ipaddress

import pytest

from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import file_http_source
from datafoundation.connect.egress import EgressDenied, EgressPolicy, PinnedTarget
from datafoundation.connect.file_http_source import FileHttpSources, SourceDefinition, _load_slots
from datafoundation.connect.http import transport
from datafoundation.connect.repository import SourceConflict
from datafoundation.pipeline.lineage_read import LineageRead, parse_node
from datafoundation.store import CheckViolation, Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("06:C-20")
def test_real_http_and_file_source_registry(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    captured: list[bytes] = []

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant = await new_tenant(db)
        user = await new_member(db, tenant, identity="owner")
        principal = await resolve_session(db, user.token)
        other = await new_tenant(db)
        outsider = await new_member(db, other, identity="owner")
        wrong = await resolve_session(db, outsider.token)
        for t in (tenant, other):
            async with db.in_tenant(t) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                captured.append(request)
                data = b'[{"id":1,"name":"synthetic"}]'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                    + data
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            svc = FileHttpSources(db, settings)
            config = {
                "spec_version": 1,
                "base_url": f"http://fixture.test:{port}",
                "auth": {"type": "bearer", "secret": "token"},
                "test_endpoint": "orders",
                "read_endpoints": [
                    {
                        "key": "orders",
                        "name": "Orders",
                        "method": "GET",
                        "path": "/orders",
                        "fields": [
                            {"name": "id", "path": "$.id", "type": "integer"},
                            {"name": "name", "path": "$.name", "type": "string"},
                        ],
                    }
                ],
            }
            definition = SourceDefinition("orders", "Orders", "http_api", config)
            actual_blocked = SourceDefinition(
                "bad", "Bad", "http_api", {**config, "base_url": f"http://127.0.0.1:{port}"}
            )
            with pytest.raises(SourceConflict, match="egress_blocked"):
                await svc.create(principal, actual_blocked, {"token": Secret("synthetic")})

            async def fixture_pin(policy: EgressPolicy, host: str, requested: int) -> PinnedTarget:
                if host != "fixture.test" or requested != port:
                    raise EgressDenied("egress_blocked", "synthetic fixture only")
                return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), requested)

            monkeypatch.setattr(file_http_source, "pin_target", fixture_pin)
            monkeypatch.setattr(transport, "pin_target", fixture_pin)
            source = await svc.create(principal, definition, {"token": Secret("synthetic-old")})
            assert (
                source.kind == "http_api" and source.credential_set and source.lifecycle == "draft"
            )
            assert captured == []
            with pytest.raises(SourceConflict):
                await svc.test_http(wrong, source.id)
            with pytest.raises(SourceConflict, match="source_not_verified"):
                await svc.enable(principal, source.id)
            updated = await svc.replace_http_slots(
                principal, source.id, 1, {"token": Secret("synthetic-new")}
            )
            assert updated.config_version == 2
            async with db.in_tenant(tenant) as tx:
                assert (await _load_slots(tx, tenant, source.id, 2, settings.master_key, config))[
                    "token"
                ].reveal() == "synthetic-new"
                row = await tx.fetchrow(
                    "SELECT config::text,credential_version FROM df.sources WHERE id=$1", source.id
                )
                assert row is not None and "synthetic-new" not in row["config"]
                encrypted = await tx.fetchval(
                    "SELECT ciphertext FROM df.sealed_secrets WHERE owner_id=$1", source.id
                )
                assert b"synthetic-new" not in encrypted
                with pytest.raises(SourceConflict, match="credential_missing"):
                    await _load_slots(tx, tenant, source.id, 1, settings.master_key, config)
            async with db.in_tenant(other) as tx:
                with pytest.raises(SourceConflict, match="credential_missing"):
                    await _load_slots(tx, other, source.id, 2, settings.master_key, config)
            with pytest.raises(SourceConflict):
                await svc.enable(wrong, source.id)
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.lineage_edges WHERE from_id=$1", str(source.id)
                    )
                    == 0
                )
            assert (await svc.test_http(principal, source.id)).ok
            assert len(captured) == 1 and b"Bearer synthetic-new" in captured[0]
            enabled = await svc.enable(principal, source.id)
            assert enabled.lifecycle == "enabled"
            async with db.in_tenant(tenant) as tx:
                dataset = await tx.fetchrow(
                    "SELECT id,kind,origin,physical::text FROM df.datasets WHERE source_id=$1",
                    source.id,
                )
                assert dataset and dataset["kind"] == "api" and dataset["origin"] == "endpoint"
                columns = await tx.fetch(
                    "SELECT name,logical_type FROM df.dataset_columns WHERE dataset_id=$1 "
                    "ORDER BY ordinal",
                    dataset["id"],
                )
                assert [(r["name"], r["logical_type"]) for r in columns] == [
                    ("id", "integer"),
                    ("name", "string"),
                ]
                edge = await tx.fetchrow(
                    """SELECT from_id,to_id,via_type,via_id FROM df.lineage_edges WHERE to_id=$1""",
                    str(dataset["id"]),
                )
                assert edge is not None and dict(edge) == {
                    "from_id": str(source.id),
                    "to_id": str(dataset["id"]),
                    "via_type": "registration",
                    "via_id": str(dataset["id"]),
                }
            graph = await LineageRead(db).graph(
                principal, parse_node(f"source:{source.id}"), "down", 2
            )
            assert len(graph.edges) == 1 and graph.edges[0].via.id == dataset["id"]
            async with db.in_tenant(other) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.datasets WHERE source_id=$1", source.id
                    )
                    == 0
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.lineage_edges WHERE from_id=$1", str(source.id)
                    )
                    == 0
                )

            second = await svc.create(
                principal,
                SourceDefinition("orders2", "Orders 2", "http_api", config),
                {"token": Secret("synthetic-second")},
            )
            assert (await svc.test_http(principal, second.id)).ok
            await migrated_db.owner_fetch(
                "ALTER TABLE df.lineage_edges ADD CONSTRAINT test_reject_http "
                "CHECK(via_type<>'registration') NOT VALID"
            )
            try:
                with pytest.raises(CheckViolation):
                    await svc.enable(principal, second.id)
            finally:
                await migrated_db.owner_fetch(
                    "ALTER TABLE df.lineage_edges DROP CONSTRAINT test_reject_http"
                )
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval("SELECT lifecycle FROM df.sources WHERE id=$1", second.id)
                    == "draft"
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.datasets WHERE source_id=$1", second.id
                    )
                    == 0
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.lineage_edges WHERE from_id=$1", str(second.id)
                    )
                    == 0
                )
            assert (await svc.enable(principal, second.id)).lifecycle == "enabled"
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.lineage_edges WHERE from_id=$1", str(second.id)
                    )
                    == 1
                )
                # Explicit synthetic legacy shape: existing dataset has no edge.
                # Re-enable unchanged must not retrospectively invent provenance.
                await tx.execute("DELETE FROM df.lineage_edges WHERE from_id=$1", str(second.id))
                await tx.execute(
                    "UPDATE df.sources SET lifecycle='disabled' WHERE id=$1", second.id
                )
            assert (await svc.enable(principal, second.id)).lifecycle == "enabled"
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.datasets WHERE source_id=$1", second.id
                    )
                    == 1
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.lineage_edges WHERE from_id=$1", str(second.id)
                    )
                    == 0
                )
            file = await svc.create(principal, SourceDefinition("fileset", "Files", "file", {}))
            assert not file.credential_set and file.lifecycle == "draft"
            with pytest.raises(SourceConflict, match="source_not_verified"):
                await svc.enable(principal, file.id)

    run(with_db(migrated_db, body))
