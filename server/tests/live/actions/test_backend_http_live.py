from __future__ import annotations

import asyncio
import ipaddress
import json
from uuid import uuid4

import httpx
import pytest

from datafoundation.actions.backend import ProductionBackend
from datafoundation.actions.definitions import Definition, Definitions
from datafoundation.actions.params import ActionFailure
from datafoundation.actions.routes import router
from datafoundation.actions.runs import Actions, Caller
from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import file_http_source
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.file_http_source import FileHttpSources, SourceDefinition
from datafoundation.connect.http import transport
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext
from datafoundation.jobs.runtime import build_registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("06:C-36")
def test_full_durable_http_backend_synthetic(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    calls: list[tuple[bytes, bytes]] = []

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        user = await new_member(db, tenant, identity="owner")
        principal = await resolve_session(db, user.token)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                hdr = await reader.readuntil(b"\r\n\r\n")
                length = 0
                for line in hdr.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                payload = await reader.readexactly(length) if length else b""
                calls.append((hdr, payload))
                data = b'[{"id":1}]' if b"/read " in hdr else b'{"ok":true}'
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

            async def pin(policy: EgressPolicy, host: str, requested: int) -> PinnedTarget:
                assert host == "fixture.test" and requested == port
                return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), requested)

            monkeypatch.setattr(file_http_source, "pin_target", pin)
            monkeypatch.setattr(transport, "pin_target", pin)
            source_spec = {
                "spec_version": 1,
                "base_url": f"http://fixture.test:{port}",
                "auth": {"type": "bearer", "secret": "token"},
                "test_endpoint": "read",
                "read_endpoints": [
                    {"key": "read", "name": "Read", "method": "GET", "path": "/read"}
                ],
                "write_endpoints": [
                    {
                        "key": "send",
                        "name": "Send",
                        "method": "POST",
                        "path": "/send",
                        "body": {"order": "{{params.order}}"},
                        "existence_check": {"path": "/exists"},
                        "idempotency_header": "Idempotency-Key",
                    }
                ],
            }
            sources = FileHttpSources(db, settings)
            source = await sources.create(
                principal,
                SourceDefinition("fixture", "Fixture", "http_api", source_spec, allow_actions=True),
                {"token": Secret("fixture-token")},
            )
            assert (await sources.test_http(principal, source.id)).ok
            assert (await sources.enable(principal, source.id)).lifecycle == "enabled"
            schema = {
                "type": "object",
                "additionalProperties": False,
                "required": ["order"],
                "properties": {"order": {"type": "string", "maxLength": 20}},
            }
            defs = Definitions(db)
            action = await defs.create(
                principal,
                Definition(
                    "send",
                    "Send",
                    "Synthetic HTTP action",
                    source.id,
                    {"kind": "http", "write_endpoint": "send"},
                    schema,
                    "Send {{params.order}}",
                ),
            )
            assert not (await defs.get(principal, action))["enabled"]
            with pytest.raises(ActionFailure, match="action_disabled"):
                await defs.set_enabled(principal, action, True)
            service = Actions(db, settings.master_key, ProductionBackend(db, settings))
            caller = Caller(tenant, user.user_id, "web", uuid4())
            with pytest.raises(ActionFailure, match="action_disabled"):
                await service.propose(caller, action, {"order": "fixture-order"})
            author = Caller(tenant, user.user_id, "web", uuid4(), trial=True, author_trial=True)
            trial = await service.propose(author, action, {"order": "fixture-order"})
            assert calls[1][0].startswith(b"GET /exists")
            assert (await service.confirm(caller, trial.id)).status == "canceled"
            await defs.set_enabled(principal, action, True)
            assert (await defs.get(principal, action))["enabled"]
            proposed = await service.propose(caller, action, {"order": "fixture-order"})
            assert proposed.status == "pending_confirmation" and len(calls) == 3
            assert calls[2][0].startswith(b"GET /exists")
            with pytest.raises(ActionFailure, match="validation_failed"):
                await service.confirm(caller, proposed.id)
            assert (
                await service.confirm(caller, proposed.id, confirm_irreversible=True)
            ).status == "running"
            assert len(calls) == 3
            reg = build_registry(settings, db=db)
            assert "action_execute" in reg.claimable(embedded=True)
            job = await claim(db, ("action_execute",), 2, "fixture-http-worker")
            assert job and job.target_id == proposed.id
            handler = reg.get("action_execute")
            assert handler
            result = await handler.handler(JobContext(db, job, SYSTEM_CLOCK))
            assert result == {"status": "succeeded"} and len(calls) == 4
            assert calls[3][0].startswith(b"POST /send")
            assert b"Bearer fixture-token" in calls[3][0]
            assert b"idempotency-key:" in calls[3][0].lower()
            assert json.loads(calls[3][1]) == {"order": "fixture-order"}
            assert await handler.handler(JobContext(db, job, SYSTEM_CLOCK)) == {
                "status": "succeeded"
            }
            assert len(calls) == 4
            async with db.in_tenant(tenant) as tx:
                assert await finish(tx, job, "done", result=result)
            # The actual registered page router, real cookie/session and RLS.
            app = create_app(settings, db, StaticReadiness(), routers=[router])
            headers = {
                "cookie": f"__Host-df_session={user.token}; __Host-df_csrf=csrf",
                "x-csrf-token": "csrf",
            }
            other = await new_tenant(db)
            outsider = await new_member(db, other, identity="owner")
            outsider_headers = {
                "cookie": f"__Host-df_session={outsider.token}; __Host-df_csrf=csrf",
                "x-csrf-token": "csrf",
            }
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as api:
                path = "/api/v1/actions"
                doc = {
                    "key": "draft",
                    "name": "Draft",
                    "description": "Synthetic HTTP draft",
                    "source_id": str(source.id),
                    "target": {"kind": "http", "write_endpoint": "send"},
                    "params_schema": schema,
                    "confirm_template": "Send {{params.order}}",
                }
                assert (await api.post(path, json=doc)).status_code == 401
                assert (
                    await api.post(path, json=doc, headers={"cookie": headers["cookie"]})
                ).status_code == 403
                created = await api.post(path, json=doc, headers=headers)
                assert created.status_code == 201, created.text
                draft = created.json()["id"]
                assert created.json()["enabled"] is False
                draft_path = f"{path}/{draft}"
                assert (await api.get(draft_path, headers=outsider_headers)).status_code == 404
                update = {**doc, "enabled": True}
                assert (await api.put(draft_path, json=update, headers=headers)).status_code == 409
                preflight = await api.post(
                    f"{draft_path}/preview", json={"params": {"order": "draft"}}, headers=headers
                )
                assert preflight.status_code == 201, preflight.text
                repeated = await api.post(
                    f"{draft_path}/preview", json={"params": {"order": "draft"}}, headers=headers
                )
                assert (
                    repeated.status_code == 200
                    and repeated.json()["action_run_id"] == preflight.json()["action_run_id"]
                )
                run_id = preflight.json()["action_run_id"]
                run_path = f"/api/v1/action-runs/{run_id}"
                history = await api.get(run_path, headers=headers)
                assert history.status_code == 200, history.text
                assert history.json()["trial"] and "params_secret_id" not in history.json()
                assert (await api.get(run_path, headers=outsider_headers)).status_code == 404
                assert (
                    await api.post(
                        run_path + "/execute", json={"confirm_irreversible": True}, headers=headers
                    )
                ).status_code == 409
                enabled = await api.put(draft_path, json=update, headers=headers)
                assert enabled.status_code == 200 and enabled.json()["enabled"], enabled.text
                changed = await api.put(
                    draft_path,
                    json={**update, "confirm_template": "Changed {{params.order}}"},
                    headers=headers,
                )
                assert changed.status_code == 409
                disabled = await api.put(
                    draft_path,
                    json={
                        **update,
                        "enabled": False,
                        "confirm_template": "Changed {{params.order}}",
                    },
                    headers=headers,
                )
                assert disabled.status_code == 200 and disabled.json()["version"] == 2, (
                    disabled.text
                )
                assert (
                    await api.put(
                        draft_path,
                        json={**update, "confirm_template": "Changed {{params.order}}"},
                        headers=headers,
                    )
                ).status_code == 409
                assert (await api.get(path, headers=headers)).json()["total"] == 2
                listed = await api.get("/api/v1/action-runs", headers=headers)
                assert listed.status_code == 200 and listed.json()["total"] >= 2, listed.text
                assert (await api.delete(draft_path, headers=headers)).status_code == 204
                assert (await api.get(run_path, headers=headers)).status_code == 200
                assert sum(h.startswith(b"POST") for h, _ in calls) == 1

    run(with_db(migrated_db, body))
