"""Actual Ed25519 MCP caller -> original PG policy -> locked DuckDB -> audited result."""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from datafoundation.bridge.repository import LoginRepository
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier, Unauthorized
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.engine.async_query import AsyncSnapshotEngine
from datafoundation.engine.cache import CacheLimits, InstanceCache
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway.agent import AgentCaller
from datafoundation.gateway.registry import MountedDataset, TrustedCatalogRegistry
from datafoundation.gateway.rewrite import CatalogEntry, GatewayError
from datafoundation.gateway.service import QueryService
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


@pytest.mark.security
@pytest.mark.req("11:11-10")
def test_signed_agent_query_without_web_session_and_atomic_result(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    async def body(db: Database) -> None:
        tenant, other = await new_tenant(db), await new_tenant(db)
        member = await new_member(db, tenant)
        peer = await new_member(db, tenant)
        outsider = await new_member(db, other, identity="owner")
        dataset = uuid4()
        columns = [uuid4() for _ in range(4)]
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
                await tx.execute(
                    "UPDATE df.zens_installations SET scopes=ARRAY['agent.tools','openid']"
                )
                # No live web session can be used for any of these signed callers.
                await tx.execute(
                    "UPDATE df.web_sessions SET ended_at=clock_timestamp(),end_reason='logout'"
                )
        async with db.platform() as tx:
            client = await tx.fetchval("SELECT client_id FROM df.zens_link WHERE id=1")
        installations: dict[UUID, UUID] = {}
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                installations[tid] = await tx.fetchval(
                    "SELECT installation_id FROM df.zens_installations"
                )
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                VALUES($1,$2,'raw','orders','lake','file_snapshot','upload',$3)""",
                dataset,
                tenant,
                member.user_id,
            )
            for i, (name, logical, sql_type, sensitivity) in enumerate(
                (
                    ("id", "integer", "INTEGER", "public"),
                    ("region", "string", "VARCHAR", "internal"),
                    ("phone", "string", "VARCHAR", "masked"),
                    ("secret", "string", "VARCHAR", "secret"),
                )
            ):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                    logical_type,engine_type,sensitivity)
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8)""",
                    columns[i],
                    tenant,
                    dataset,
                    i + 1,
                    name,
                    logical,
                    sql_type,
                    sensitivity,
                )
            await tx.execute(
                "UPDATE df.dataset_columns SET mask_fn='mask_phone' WHERE id=$1", columns[2]
            )
            for user in (member.user_id, peer.user_id):
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions,column_default,row_filter)
                    VALUES($1,'member',$2,'dataset',$3,ARRAY['discover','query'],'visible',$4::jsonb)""",
                    tenant,
                    str(user),
                    str(dataset),
                    json.dumps({"col": str(columns[1]), "op": "eq", "value": "east"}),
                )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            snapshot = await load_snapshot_tx(tx, tenant, member.user_id, "agent")
            ds = next(d for d in snapshot.datasets if d.id == dataset)
            stamp = await tx.fetchval("SELECT updated_at FROM df.datasets WHERE id=$1", dataset)
        private = Ed25519PrivateKey.generate()
        public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

        async def fetch_keys() -> dict[str, object]:
            return {
                "keys": [
                    {
                        "kty": "OKP",
                        "crv": "Ed25519",
                        "alg": "EdDSA",
                        "use": "sig",
                        "kid": "synthetic",
                        "x": _b64(public),
                    }
                ]
            }

        verifier = TokenVerifier(JWKSCache(fetch_keys), str(client), "df")
        repository = LoginRepository(db)

        async def signed(tid: UUID, user: UUID, turn: UUID, tool: str = "sql_query") -> AgentCaller:
            now = int(SYSTEM_CLOCK.now().timestamp())
            claims = {
                "iss": "zens",
                "aud": ["zens-api", str(client)],
                "ext": "df",
                "cid": str(client),
                "tid": str(tid),
                "iid": str(installations[tid]),
                "sub": str(user),
                "jti": str(uuid4()),
                "iat": now,
                "exp": now + 120,
                "scope": "openid",
                "pur": "tool",
                "trn": str(turn),
                "tcl": tool,
            }
            header = _b64(
                json.dumps({"alg": "EdDSA", "typ": "zens-user+jwt", "kid": "synthetic"}).encode()
            )
            payload = _b64(json.dumps(claims).encode())
            token = f"{header}.{payload}." + _b64(private.sign(f"{header}.{payload}".encode()))
            verified = await verifier.callback(
                f"Bearer {token}",
                purpose="tool",
                installation=repository.installation_exists,
                tool="sql_query",
            )
            return AgentCaller(
                UUID(verified["tid"]),
                UUID(verified["sub"]),
                UUID(verified["iid"]),
                UUID(verified["cid"]),
                UUID(verified["trn"]),
                uuid4(),
                verified["tcl"],
                frozenset(verified["scope"].split()),
                verified["exp"],
                zens_request_id="synthetic-request",
                agent_key="fixture",
                agent_version=1,
            )

        ext = tmp_path / "extensions"
        ext.mkdir()
        for tid in (tenant, other):
            (tmp_path / "files" / str(tid)).mkdir(parents=True)
        cache = InstanceCache(CacheLimits(1024))
        engine = AsyncSnapshotEngine(cache)
        runtime = ServerSnapshotRuntime(tmp_path, ext, cache, engine)
        registry = TrustedCatalogRegistry(runtime)
        registry.publish(
            tenant,
            1,
            {"raw.orders": MountedDataset(CatalogEntry(ds, ("memory", "main", "orders")), stamp)},
        )
        registry.publish(other, 1, {})
        with cache.acquire(tenant, 1) as lease:
            lease.cursor.execute(
                "CREATE TABLE orders(id INTEGER,region VARCHAR,phone VARCHAR,secret VARCHAR); "
                "INSERT INTO orders VALUES (1,'east','13800001111','private'),"
                "(2,'west','13900002222','private2')"
            )
        service = QueryService(db, registry)
        turn = uuid4()
        caller = await signed(tenant, member.user_id, turn)
        try:
            with pytest.raises(Unauthorized):
                await signed(tenant, member.user_id, turn, tool="dataset_describe")
            first = await service.execute_agent(caller, "SELECT id,phone FROM raw.orders")
            assert first.rows == ((1, "138****1111"),) and first.result_code == "r1"
            assert first.dataset_ids == (dataset,)
            assert [c["masked"] for c in first.columns] == [False, True]
            same = await service.execute_agent(caller, "SELECT id FROM result.r1")
            assert same.rows == ((1,),) and same.result_code == "r2"
            with pytest.raises(GatewayError, match="column_not_found"):
                await service.execute_agent(caller, "SELECT secret FROM raw.orders")
            for wrong in (
                await signed(tenant, peer.user_id, turn),
                await signed(tenant, member.user_id, uuid4()),
                await signed(other, outsider.user_id, turn),
            ):
                with pytest.raises(GatewayError, match="dataset_not_found"):
                    await service.execute_agent(wrong, "SELECT * FROM result.r1")
            async with db.in_tenant(tenant) as tx:
                result = await tx.fetchrow(
                    "SELECT logical_sql,columns::text,source_datasets::text FROM df.agent_results "
                    "WHERE user_id=$1 AND turn_id=$2 AND code='r1'",
                    member.user_id,
                    turn,
                )
                assert (
                    result is not None
                    and result["logical_sql"] == "SELECT id,phone FROM raw.orders"
                )
                assert "13800001111" not in str(result) and "memory" not in str(result)
                audit = await tx.fetchrow(
                    "SELECT agent_tool,agent_key,agent_version,zens_request_id,"
                    "agent_turn_id,result_refs::text "
                    "FROM df.access_log WHERE query_id=$1",
                    same.query_id,
                )
                assert audit is not None and audit["agent_tool"] == "sql_query"
                assert audit["agent_turn_id"] == turn and audit["agent_key"] == "fixture"
                assert json.loads(audit["result_refs"]) == ["r1"]
            # An earlier snapshot version is metadata only. Current logical
            # data is reexecuted and the result explicitly warns of change.
            changed_turn = uuid4()
            changed_caller = await signed(tenant, member.user_id, changed_turn)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """WITH n AS (SELECT clock_timestamp() AS t)
                    INSERT INTO df.agent_results(tenant_id,user_id,turn_id,code,tool,logical_sql,
                      columns,source_datasets,created_at,expires_at)
                    SELECT $1,$2,$3,'r1','sql_query',$4,'[]'::jsonb,$5::jsonb,t,
                      t+interval '30 minutes' FROM n""",
                    tenant,
                    member.user_id,
                    changed_turn,
                    "SELECT id FROM raw.orders",
                    json.dumps([{"dataset_id": str(dataset), "snapshot_id": str(uuid4())}]),
                )
            warned = await service.execute_agent(changed_caller, "SELECT id FROM result.r1")
            assert warned.rows == ((1,),) and warned.source_changed and warned.result_code == "r2"
            assert not same.source_changed
            # All 20 codes can be allocated, a 21st result is intentionally unnumbered.
            for i in range(3, 21):
                q = await service.execute_agent(caller, "SELECT 1")
                assert q.result_code == f"r{i}"
            assert (await service.execute_agent(caller, "SELECT 1")).result_code is None
            # Actual installation scope revocation after native query but before audit.
            original = engine.query

            async def revoke(*args: object, **kwargs: object) -> object:
                got = await original(*args, **kwargs)  # type: ignore[arg-type]
                async with db.in_tenant(tenant) as tx:
                    await tx.execute("UPDATE df.zens_installations SET scopes=ARRAY['openid']")
                return got

            engine.query = revoke  # type: ignore[method-assign,assignment]
            with pytest.raises(GatewayError, match="permission_denied"):
                await service.execute_agent(caller, "SELECT id FROM raw.orders")
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.agent_results WHERE user_id=$1 AND turn_id=$2",
                        member.user_id,
                        turn,
                    )
                    == 20
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.access_log WHERE channel='agent' "
                        "AND status='denied' "
                        "AND error_code='permission_denied' AND rows_returned=0 "
                        "AND agent_turn_id=$1",
                        turn,
                    )
                    >= 1
                )
            engine.query = original  # type: ignore[method-assign]
            with pytest.raises(GatewayError, match="unauthorized"):
                await service.execute_agent(replace(caller, exp=1), "SELECT 1")
        finally:
            assert runtime.close()

    run(with_db(migrated_db, body))
