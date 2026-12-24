from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.api.errors import install_error_handlers
from datafoundation.bridge.protocol import ProtocolContext, create_protocol_router
from datafoundation.bridge.repository import LoginRepository
from datafoundation.bridge.tools.readers import SqlQuery
from datafoundation.bridge.tools.service import Tools
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.engine.async_query import AsyncSnapshotEngine
from datafoundation.engine.cache import CacheLimits, InstanceCache
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway.registry import MountedDataset, TrustedCatalogRegistry
from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.gateway.service import QueryService
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from tests.bridge.test_sso_flow import Setup
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


@pytest.mark.parametrize("inherited", [False, True])
def test_signed_mcp_sql_real_gateway_no_session(
    migrated_db: MetaDb, tmp_path: Path, inherited: bool
) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        member = await new_member(db, tenant)
        dataset, region = uuid4(), uuid4()
        async with db.platform() as tx:
            client_id = await tx.fetchval("SELECT client_id FROM df.zens_link WHERE id=1")
        async with db.in_tenant(tenant) as tx:
            install = await tx.fetchval("SELECT installation_id FROM df.zens_installations")
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute(
                "UPDATE df.zens_installations SET scopes=ARRAY['agent.tools','openid']"
            )
            await tx.execute(
                "UPDATE df.web_sessions SET ended_at=clock_timestamp(),end_reason='logout'"
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                   VALUES($1,$2,'raw','orders','lake','file_snapshot','upload',$3)""",
                dataset,
                tenant,
                member.user_id,
            )
            for i, (id_, name, sensitivity) in enumerate(
                [
                    (uuid4(), "code", "public"),
                    (region, "region", "internal"),
                    (uuid4(), "phone", "masked"),
                    (uuid4(), "secret", "secret"),
                ],
                1,
            ):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                       logical_type,engine_type,sensitivity)
                       VALUES($1,$2,$3,$4,$5,'string','VARCHAR',$6)""",
                    id_,
                    tenant,
                    dataset,
                    i,
                    name,
                    sensitivity,
                )
            await tx.execute(
                "UPDATE df.dataset_columns SET mask_fn='mask_phone' WHERE name='phone'"
            )
            await tx.execute(
                """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions,column_default,row_filter)
                    VALUES($1,'member',$2,'dataset',$3,ARRAY['discover','query'],'visible',$4::jsonb)""",
                tenant,
                str(member.user_id),
                str(dataset),
                json.dumps(
                    {
                        "inherit_object": {
                            "object": "equipment",
                            "match": "identity",
                            "columns": [str(region)],
                        }
                    }
                    if inherited
                    else {"col": str(region), "op": "eq", "value": "east"}
                ),
            )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            snapshot = await load_snapshot_tx(tx, tenant, member.user_id, "agent")
            ds = next(d for d in snapshot.datasets if d.id == dataset)
            stamp = await tx.fetchval("SELECT updated_at FROM df.datasets WHERE id=$1", dataset)
        ext = tmp_path / "extensions"
        ext.mkdir()
        (tmp_path / "files" / str(tenant)).mkdir(parents=True)
        cache = InstanceCache(CacheLimits(1024))
        engine = AsyncSnapshotEngine(cache)
        runtime = ServerSnapshotRuntime(tmp_path, ext, cache, engine)
        registry = TrustedCatalogRegistry(runtime)
        registry.publish(
            tenant,
            1,
            {"raw.orders": MountedDataset(CatalogEntry(ds, ("memory", "main", "orders")), stamp)},
        )
        with cache.acquire(tenant, 1) as lease:
            lease.cursor.execute(
                "CREATE TABLE orders(code VARCHAR,region VARCHAR,phone VARCHAR,secret VARCHAR); "
                "INSERT INTO orders VALUES ('a','east','13800001111','private'),"
                "('b','west','13900002222','private2')"
            )
        # Real signed token with the actual DB pairing client identifier.
        setup = Setup()
        setup.now = SYSTEM_CLOCK.now()
        setup.client_id, setup.tenant, setup.install, setup.user = map(
            str, (client_id, tenant, install, member.user_id)
        )
        # Verifier has immutable audience from construction, rebuild for actual paired cid.
        from datafoundation.bridge.tokens import JWKSCache, TokenVerifier

        verifier = TokenVerifier(JWKSCache(setup.client.jwks), str(client_id), "df")
        repo = LoginRepository(db)
        mode = "own"

        async def visible(
            tid: UUID, uid: UUID, version: int, obj: str, match: str
        ) -> tuple[bool, tuple[tuple[str, ...], ...], frozenset[str]]:
            assert (tid, uid, version, obj, match) == (
                tenant,
                member.user_id,
                1,
                "equipment",
                "identity",
            )
            if mode == "error":
                raise TimeoutError
            if mode == "changed":
                async with db.in_tenant(tenant) as tx:
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            return False, (() if mode == "empty" else (("east",),)), frozenset()

        tools = Tools(
            db,
            sql_query=SqlQuery(QueryService(db, registry), visible if inherited else None),
        )
        app = FastAPI()
        install_error_handlers(app)

        async def current() -> bool:
            return True

        app.include_router(
            create_protocol_router(
                ProtocolContext(
                    verifier, repo.installation_exists, repo.claim_replay, current, tools=tools
                )
            )
        )
        turn = uuid4()

        def token(t: UUID) -> str:
            return setup.sign(
                "zens-user+jwt",
                setup.base(120)
                | {
                    "aud": ["zens-api", str(client_id)],
                    "cid": str(client_id),
                    "pur": "tool",
                    "ext": "df",
                    "tcl": "sql_query",
                    "scope": "openid",
                    "trn": str(t),
                },
            )

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as http:

                async def query(sql: str, t: UUID = turn) -> dict[str, Any]:
                    response = await http.post(
                        "/zens/v1/mcp",
                        headers={
                            "Authorization": f"Bearer {token(t)}",
                            "ZenS-Protocol-Version": "1.0",
                        },
                        json={
                            "jsonrpc": "2.0",
                            "id": "fixture",
                            "method": "tools/call",
                            "params": {
                                "name": "sql_query",
                                "arguments": {"sql": sql, "purpose": "测试"},
                            },
                        },
                    )
                    assert response.status_code == 200
                    result: dict[str, Any] = response.json()["result"]
                    return result

                first = await query("SELECT code,phone FROM raw.orders")
                assert first["structuredContent"]["rows"] == [["a", "138****1111"]]
                assert "result.r1" in first["content"][0]["text"]
                assert (await query("SELECT code FROM result.r1"))["structuredContent"]["rows"] == [
                    ["a"]
                ]
                assert (await query("SELECT secret FROM raw.orders"))["structuredContent"]["error"][
                    "code"
                ] == "column_not_found"
                assert (await query("SELECT code FROM result.r1", uuid4()))["structuredContent"][
                    "error"
                ]["code"] == "dataset_not_found"
                async with db.in_tenant(tenant) as tx:
                    assert await tx.fetchval("SELECT count(*) FROM df.agent_results") == 2
                if inherited:
                    mode = "empty"
                    assert (await query("SELECT code FROM raw.orders"))["structuredContent"][
                        "rows"
                    ] == []
                    mode = "error"
                    assert (await query("SELECT code FROM raw.orders"))["structuredContent"][
                        "error"
                    ]["code"] == "zens_unavailable"
                    mode = "changed"
                    assert (await query("SELECT code FROM raw.orders"))["structuredContent"][
                        "error"
                    ]["code"] == "permission_denied"
                async with db.in_tenant(tenant) as tx:
                    await tx.execute("UPDATE df.zens_installations SET scopes=ARRAY['openid']")
                assert (await query("SELECT code FROM raw.orders"))["isError"] is True
        finally:
            await setup.client.aclose()
            assert runtime.close()

    run(with_db(migrated_db, body))
