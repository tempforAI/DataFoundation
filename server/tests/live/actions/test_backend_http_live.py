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
from tests.live.connect.test_source_epoch_live import _prepared
from tests.live.store.test_key_epoch_db_live import _transition
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("06:C-36")
@pytest.mark.parametrize(
    "epoch_change",
    [pytest.param("", id="original"), "before-dispatch", "after-dispatch"],
)
def test_full_durable_http_backend_synthetic(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch, epoch_change: str
) -> None:
    env = base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn)
    settings = load_settings(env, Role.SERVER)
    calls: list[tuple[bytes, bytes]] = []

    async def body(db: Database) -> None:
        flip = False
        await initialize_source_epoch(db, settings.master_key)
        tenant = await new_tenant(db)
        user = await new_member(db, tenant, identity="owner")
        principal = await resolve_session(db, user.token)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal flip
            try:
                hdr = await reader.readuntil(b"\r\n\r\n")
                length = 0
                for line in hdr.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                payload = await reader.readexactly(length) if length else b""
                calls.append((hdr, payload))
                if flip and epoch_change == "after-dispatch" and hdr.startswith(b"POST /send"):
                    # The synthetic remote has accepted the mutation before
                    # the state changes, then returns explicit success.
                    flip = False
                    await _transition(migrated_db, "rewrapping", 2, 1, 4)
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
                nonlocal flip
                assert host == "fixture.test" and requested == port
                if flip and epoch_change == "before-dispatch":
                    flip = False
                    await _transition(migrated_db, "rewrapping", 2, 1, 4)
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
            if epoch_change:
                # Both payloads really remain sealed using legacy K1 until
                # operator rewrap. No test writes plaintext into the DB.
                racing = await service.propose(caller, action, {"order": "race"})
                pending = await service.propose(caller, action, {"order": "pending"})
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT kek_id FROM df.sealed_secrets WHERE owner_id=$1 "
                            "AND owner_kind='action_params'",
                            pending.id,
                        )
                        == 1
                    )
                next_master = Secret(random_key())
                await _prepared(migrated_db, settings.master_key, next_master)
                fresh_settings = load_settings(
                    env
                    | {
                        "DF_MASTER_KEY": next_master.reveal(),
                        "DF_MASTER_KEY_PREVIOUS": settings.master_key.reveal(),
                    },
                    Role.SERVER,
                )
                next_service = Actions(
                    db,
                    next_master,
                    ProductionBackend(db, fresh_settings),
                    previous=settings.master_key,
                )
                before = len(calls)
                # A standby configured with the future key can authenticate
                # the previous key but does not have current write authority.
                with pytest.raises(ActionFailure, match="action_execution_failed"):
                    await next_service.propose(caller, action, {"order": "standby"})
                with pytest.raises(ActionFailure, match="action_execution_failed"):
                    await next_service.confirm(caller, pending.id, confirm_irreversible=True)
                assert len(calls) == before
                await service.confirm(caller, racing.id, confirm_irreversible=True)
                racing_job = await claim(db, ("action_execute",), 2, "fixture-http-worker")
                assert racing_job and racing_job.target_id == racing.id
                flip = True
                actual = await handler.handler(JobContext(db, racing_job, SYSTEM_CLOCK))
                assert not flip
                if epoch_change == "before-dispatch":
                    assert actual == {"status": "failed"} and len(calls) == before
                    assert (await service.status(tenant, racing.id)).code == "permission_denied"
                else:
                    assert actual == {"status": "succeeded"} and len(calls) == before + 1
                    assert calls[-1][0].startswith(b"POST /send")
                    assert json.loads(calls[-1][1]) == {"order": "race"}
                before = len(calls)
                assert await handler.handler(JobContext(db, racing_job, SYSTEM_CLOCK)) == actual
                assert len(calls) == before
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, racing_job, "done", result=actual)

                with pytest.raises(ActionFailure, match="action_execution_failed"):
                    await service.propose(caller, action, {"order": "old-node"})
                with pytest.raises(ActionFailure, match="action_execution_failed"):
                    await service.confirm(caller, pending.id, confirm_irreversible=True)
                assert len(calls) == before
                assert (
                    await next_service.confirm(caller, pending.id, confirm_irreversible=True)
                ).status == "running"
                pending_job = await claim(db, ("action_execute",), 2, "fixture-http-worker")
                assert pending_job and pending_job.target_id == pending.id
                # Actual old worker cannot get to the durable starting marker.
                with pytest.raises(ActionFailure, match="action_execution_failed"):
                    await handler.handler(JobContext(db, pending_job, SYSTEM_CLOCK))
                assert len(calls) == before
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT started_at FROM df.action_runs WHERE id=$1", pending.id
                        )
                        is None
                    )
                new_handler = build_registry(fresh_settings, db=db).get("action_execute")
                assert new_handler
                result = await new_handler.handler(JobContext(db, pending_job, SYSTEM_CLOCK))
                assert result == {"status": "succeeded"} and len(calls) == before + 1
                assert b"Bearer fixture-token" in calls[-1][0]
                assert json.loads(calls[-1][1]) == {"order": "pending"}
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, pending_job, "done", result=result)
                fresh = await next_service.propose(caller, action, {"order": "fresh"})
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT kek_id FROM df.sealed_secrets WHERE owner_id=$1 "
                            "AND owner_kind='action_params'",
                            fresh.id,
                        )
                        == 2
                    )
                assert (await next_service.cancel(caller, fresh.id)).status == "canceled"
                return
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
                assert created.json()["my_actions"] == ["discover", "manage", "write"]
                assert created.json()["enable_ready"] is False
                draft_path = f"{path}/{draft}"
                assert (await api.get(draft_path, headers=outsider_headers)).status_code == 404
                member = await new_member(db, tenant)
                member_headers = {
                    "cookie": f"__Host-df_session={member.token}; __Host-df_csrf=csrf",
                    "x-csrf-token": "csrf",
                }
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,
                       resource_type,resource_ref,actions)
                       VALUES($1,'member',$2,'action',$3,ARRAY['discover'])""",
                        tenant,
                        str(member.user_id),
                        draft,
                    )
                view = await api.get(draft_path, headers=member_headers)
                assert (
                    view.json()["my_actions"] == ["discover"]
                    and view.json()["enable_ready"] is None
                )
                assert (
                    await api.post(
                        f"{draft_path}/preview",
                        json={"params": {"order": "test"}, "author_trial": True},
                        headers=member_headers,
                    )
                ).status_code == 403
                assert (
                    await api.post(
                        f"{draft_path}/preview",
                        json={"params": {"order": "test"}, "author_trial": "true"},
                        headers=headers,
                    )
                ).status_code == 422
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
                assert (await api.get(draft_path, headers=headers)).json()["enable_ready"] is True
                enabled = await api.put(
                    draft_path, json={**update, "expected_version": 1}, headers=headers
                )
                assert enabled.status_code == 200 and enabled.json()["enabled"], enabled.text
                # An explicitly requested author trial remains trial even when owner has write.
                explicit = await api.post(
                    f"{draft_path}/preview",
                    json={"params": {"order": "explicit"}, "author_trial": True},
                    headers=headers,
                )
                assert explicit.status_code == 201, explicit.text
                explicit_run = f"/api/v1/action-runs/{explicit.json()['action_run_id']}"
                assert (await api.get(explicit_run, headers=headers)).json()["trial"] is True
                assert (
                    await api.post(
                        explicit_run + "/execute",
                        json={"confirm_irreversible": True},
                        headers=headers,
                    )
                ).status_code == 409
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.grants SET actions=ARRAY['discover','write'] "
                        "WHERE subject_ref=$1 AND resource_ref=$2",
                        str(member.user_id),
                        draft,
                    )
                ordinary = await api.post(
                    f"{draft_path}/preview",
                    json={"params": {"order": "ordinary"}},
                    headers=member_headers,
                )
                assert ordinary.status_code == 201, ordinary.text
                regular_run = f"/api/v1/action-runs/{ordinary.json()['action_run_id']}"
                assert (await api.get(regular_run, headers=member_headers)).json()["trial"] is False
                assert (await api.get(draft_path, headers=member_headers)).json()["my_actions"] == [
                    "discover",
                    "write",
                ]
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.grants SET actions=ARRAY['discover'] "
                        "WHERE subject_ref=$1 AND resource_ref=$2",
                        str(member.user_id),
                        draft,
                    )
                assert (
                    await api.post(
                        regular_run + "/execute",
                        json={"confirm_irreversible": True},
                        headers=member_headers,
                    )
                ).status_code == 403
                assert (await api.get(regular_run, headers=member_headers)).json()[
                    "status"
                ] == "rejected"
                assert (await api.get(draft_path, headers=member_headers)).json()["my_actions"] == [
                    "discover"
                ]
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
                assert disabled.json()["enable_ready"] is False
                assert (
                    await api.put(
                        draft_path,
                        json={**update, "enabled": False, "expected_version": 1},
                        headers=headers,
                    )
                ).status_code == 409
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
