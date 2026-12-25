"""Real authenticated HTTP, disconnect, and native controller queue cancellation."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Callable, MutableMapping
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.api.queries import router
from datafoundation.config import Role, load_settings
from datafoundation.engine.async_query import AsyncSnapshotEngine
from datafoundation.engine.cache import CacheLimits, InstanceCache
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway import service as gateway
from datafoundation.gateway.registry import TrustedCatalogRegistry
from datafoundation.gateway.service import QueryService
from datafoundation.store import Database
from datafoundation.tenancy.principal import session_token_hash
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live
SLOW = "SELECT sum(a.n+b.n) FROM range(100000) a(n) CROSS JOIN range(100000) b(n)"


async def _wait(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


def _headers(token: str) -> dict[str, str]:
    return {
        "cookie": f"__Host-df_session={token}; __Host-df_csrf=synthetic",
        "x-csrf-token": "synthetic",
    }


def _body(qid: UUID, sql: str = SLOW) -> dict[str, str]:
    return {"query_id": str(qid), "sql": sql, "context": "console"}


@pytest.mark.security
@pytest.mark.req("08:S-06")
@pytest.mark.req("07:E-01")
def test_http_native_cancel_queue_disconnect_and_replay(
    migrated_db: MetaDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body(db: Database) -> None:
        tenant, other = await new_tenant(db), await new_tenant(db)
        member = await new_member(db, tenant, identity="owner")
        peer = await new_member(db, tenant, identity="owner")
        outsider = await new_member(db, other, identity="owner")
        second_token = secrets.token_urlsafe(32)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.web_sessions
                (tenant_id,user_id,token_hash,idle_expires_at,absolute_expires_at)
                VALUES($1,$2,$3,clock_timestamp()+interval '30 minutes',
                clock_timestamp()+interval '7 hours')""",
                tenant,
                member.user_id,
                session_token_hash(second_token),
            )
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            (tmp_path / "files" / str(tid)).mkdir(parents=True)
        ext = tmp_path / "extensions"
        ext.mkdir()
        cache = InstanceCache(CacheLimits(1024))
        engine = AsyncSnapshotEngine(cache, controller_threads=1, max_pending=4)
        runtime = ServerSnapshotRuntime(tmp_path, ext, cache, engine)
        registry = TrustedCatalogRegistry(runtime)
        registry.publish(tenant, 1, {})
        registry.publish(other, 1, {})
        service = QueryService(db, registry)
        app = create_app(
            load_settings(base_env(), Role.SERVER), db, StaticReadiness(), routers=(router,)
        )
        app.state.query_service = service
        headers = _headers(member.token)
        canceled: list[UUID] = []
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.example.test"
            ) as client:
                qid = uuid4()
                cancel_url = f"/api/v1/queries/{qid}/cancel"
                # Early arrival before admission must not pre-reserve arbitrary IDs.
                early = await client.post(cancel_url, headers=headers)
                assert early.status_code == 404
                # Old body still works; the untrusted ID header never becomes request ID.
                supplied_request_id = str(uuid4())
                fast = await client.post(
                    "/api/v1/queries",
                    headers={**headers, "X-Request-ID": supplied_request_id},
                    json=_body(qid, "SELECT 1 AS id"),
                )
                assert fast.status_code == 200 and fast.json()["query_id"] == str(qid)
                assert fast.headers["X-Request-ID"] not in {supplied_request_id, str(qid)}
                assert (await client.post(cancel_url, headers=headers)).status_code == 404
                assert (
                    await client.post("/api/v1/queries", headers=headers, json=_body(qid))
                ).status_code == 429
                for bad in (str(UUID(int=0)), "1" * 36, "a" * 32, 1, {"id": str(uuid4())}):
                    invalid = await client.post(
                        "/api/v1/queries",
                        headers=headers,
                        json={**_body(uuid4()), "query_id": bad},
                    )
                    assert invalid.status_code == 422

                # Actual DuckDB native execution, plus a query queued behind its sole controller.
                first_id, queued_id = uuid4(), uuid4()
                first = asyncio.create_task(
                    client.post("/api/v1/queries", headers=headers, json=_body(first_id))
                )
                await _wait(lambda: cache.live_leases == 1)
                queued = asyncio.create_task(
                    client.post("/api/v1/queries", headers=headers, json=_body(queued_id))
                )
                await _wait(lambda: engine.active_queries == 2)
                assert cache.live_leases == 1
                for token in (peer.token, outsider.token, second_token):
                    denied = await client.post(
                        f"/api/v1/queries/{first_id}/cancel", headers=_headers(token)
                    )
                    assert denied.status_code == 404
                collision = await client.post(
                    "/api/v1/queries", headers=_headers(peer.token), json=_body(first_id)
                )
                assert collision.status_code == 429
                assert engine.active_queries == 2 and not first.done()
                assert (
                    await client.post(f"/api/v1/queries/{queued_id}/cancel", headers=headers)
                ).status_code == 204
                assert (
                    await client.post(f"/api/v1/queries/{first_id}/cancel", headers=headers)
                ).status_code == 204
                for response in await asyncio.gather(first, queued):
                    assert (
                        response.status_code == 409
                        and response.json()["error"]["code"] == "query_canceled"
                    )
                canceled += [first_id, queued_id]
                assert engine.active_queries == 0 and cache.live_leases == 0
                assert (
                    await client.post(f"/api/v1/queries/{first_id}/cancel", headers=headers)
                ).status_code == 404

                # Deterministic cancellation while admission is active but policy loading
                # has not completed; no native slot ever acquired for this query.
                entered, release = asyncio.Event(), asyncio.Event()
                original_load = vars(gateway)["load_snapshot_tx"]

                async def pause(*args: Any, **kwargs: Any) -> Any:
                    entered.set()
                    await release.wait()
                    return await original_load(*args, **kwargs)

                monkeypatch.setattr(gateway, "load_snapshot_tx", pause)
                waiting_id = uuid4()
                waiting = asyncio.create_task(
                    client.post("/api/v1/queries", headers=headers, json=_body(waiting_id))
                )
                try:
                    async with asyncio.timeout(5):
                        await entered.wait()
                    assert (
                        await client.post(f"/api/v1/queries/{waiting_id}/cancel", headers=headers)
                    ).status_code == 204
                    assert engine.active_queries == 0
                finally:
                    release.set()
                    monkeypatch.setattr(gateway, "load_snapshot_tx", original_load)
                result = await waiting
                assert (
                    result.status_code == 409 and result.json()["error"]["code"] == "query_canceled"
                )
                canceled.append(waiting_id)

            # Actual ASGI disconnect event after native admission, not a client-side Abort
            # assertion. The app receives the real event and emits its 409 audit outcome.
            for external_task_cancel in (False, True):
                qid = uuid4()
                events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                events.put_nowait(
                    {
                        "type": "http.request",
                        "body": json.dumps(_body(qid)).encode(),
                        "more_body": False,
                    }
                )
                messages: list[dict[str, Any]] = []

                async def receive(queue: asyncio.Queue[dict[str, Any]] = events) -> dict[str, Any]:
                    return await queue.get()

                async def send(
                    message: MutableMapping[str, Any], received: list[dict[str, Any]] = messages
                ) -> None:
                    received.append(dict(message))

                scope = {
                    "type": "http",
                    "http_version": "1.1",
                    "asgi": {"version": "3.0"},
                    "method": "POST",
                    "scheme": "https",
                    "path": "/api/v1/queries",
                    "raw_path": b"/api/v1/queries",
                    "root_path": "",
                    "query_string": b"",
                    "headers": [
                        (b"content-type", b"application/json"),
                        *((k.encode(), v.encode()) for k, v in headers.items()),
                    ],
                    "client": ("127.0.0.1", 12345),
                    "server": ("df.example.test", 443),
                }
                request = asyncio.create_task(app(scope, receive, send))
                await _wait(lambda: cache.live_leases == 1)
                if external_task_cancel:
                    request.cancel()
                    await asyncio.sleep(0)
                    request.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await request
                else:
                    events.put_nowait({"type": "http.disconnect"})
                    async with asyncio.timeout(10):
                        await request
                    start = next(m for m in messages if m["type"] == "http.response.start")
                    assert start["status"] == 409
                    response = next(
                        m["body"] for m in messages if m["type"] == "http.response.body"
                    )
                    assert json.loads(response)["error"]["code"] == "query_canceled"
                canceled.append(qid)
                assert engine.active_queries == 0 and cache.live_leases == 0
            async with db.in_tenant(tenant) as tx:
                rows = await tx.fetch(
                    """SELECT query_id,status,error_code,principal_id,request_id,rows_returned
                    FROM df.access_log WHERE query_id=ANY($1::uuid[])""",
                    canceled,
                )
                assert len(rows) == len(canceled)
                for row in rows:
                    assert row["status"] == "cancelled" and row["error_code"] == "query_canceled"
                    assert row["principal_id"] == str(member.user_id)
                    assert row["request_id"] != row["query_id"] and row["rows_returned"] == 0
        finally:
            runtime.close()

    run(with_db(migrated_db, body))
