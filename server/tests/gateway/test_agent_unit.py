"""Nonlive signed-caller/result fault injection with actual locked native queries."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, cast
from uuid import uuid4

import pytest

from datafoundation.gateway.agent import AgentCaller, active_agent
from datafoundation.gateway.registry import TrustedCatalogRegistry
from datafoundation.gateway.results import expand_results, register_result, result_snapshots_changed
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.gateway.service import QueryService
from datafoundation.store import Tx
from tests.gateway.test_execution_unit import TENANT, USER, MemoryTx, P
from tests.gateway.test_execution_unit import harness as harness


def caller() -> AgentCaller:
    return AgentCaller(
        TENANT,
        USER,
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        "sql_query",
        frozenset({"openid"}),
        2000000000,
    )


@pytest.mark.security
@pytest.mark.req("11:11-10")
@pytest.mark.parametrize(
    ("attr", "value"),
    [
        ("tool", "action_execute"),
        ("scope", frozenset({"agent.tools"})),
        ("scope", ["openid"]),
        ("exp", True),
        ("exp", 0),
        ("tenant_id", "forged"),
        ("agent_version", -1),
        ("trial", "true"),
        ("zens_request_id", "x" * 101),
    ],
)
def test_caller_validation(attr: str, value: object) -> None:
    with pytest.raises(GatewayError, match="unauthorized"):
        replace(caller(), **{attr: cast(Any, value)}).validate()


class AgentRows:
    def __init__(self) -> None:
        self.row: dict[str, Any] | None = {
            "name": "member",
            "tenant_status": "active",
            "installation_status": "active",
            "scopes": ["openid", "agent.tools"],
            "fresh": True,
            "paired": True,
            "token_current": True,
        }
        self.codes: dict[str, str] = {}
        self.highest = 0
        self.inserts: list[tuple[Any, ...]] = []

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        assert "FROM df.tenants t JOIN df.zens_installations" in sql
        return self.row

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "agent_result_watermarks" in sql:
            assert isinstance(args[1], bytes) and len(args[1]) == 32
            return self.highest or None
        assert "pg_advisory_xact_lock" in sql
        return None

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "source_datasets::text" in sql:
            return [
                {"code": item[3], "source_datasets": item[-1]}
                for item in self.inserts
                if item[3] in args[3]
            ]
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        assert "INSERT INTO df.agent_results" in sql
        assert int(args[3][1:]) == self.highest + 1
        self.highest += 1
        self.codes[args[3]] = args[4]
        self.inserts.append(args)
        return "OK"


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("11:11-10")
async def test_agent_installation_gate_and_result_cap() -> None:
    rows = AgentRows()
    tx = cast(Tx, rows)
    c = caller()
    assert await active_agent(tx, c) == "member"
    assert rows.row is not None
    original = rows.row.copy()
    for key, value, code in (
        ("token_current", False, "unauthorized"),
        ("tenant_status", "suspended", "tenant_suspended"),
        ("installation_status", "disabled", "permission_denied"),
        ("scopes", ["openid"], "permission_denied"),
        ("scopes", ["agent.tools"], "permission_denied"),
        ("fresh", False, "permission_denied"),
        ("paired", False, "permission_denied"),
    ):
        rows.row = {**original, key: value}
        with pytest.raises(GatewayError, match=code):
            await active_agent(tx, c)
    rows.row = None
    with pytest.raises(GatewayError, match="unauthorized"):
        await active_agent(tx, c)
    cols = [{"name": "id", "type": "INTEGER", "masked": False}]
    for i in range(1, 21):
        got = await register_result(tx, c.tenant_id, c.user_id, c.turn_id, "SELECT 1", cols, ())
        assert got == f"r{i}"
        if i == 1:
            rows.codes.clear()  # expiry does not reset the durable counter
    rows.codes.clear()
    assert (
        await register_result(tx, c.tenant_id, c.user_id, c.turn_id, "SELECT 1", cols, ()) is None
    )
    assert len(rows.inserts) == 20 and json.loads(rows.inserts[-1][-2]) == [
        {"name": "id", "type": "INTEGER"}
    ]
    with pytest.raises(GatewayError, match="input_too_large"):
        await register_result(tx, c.tenant_id, c.user_id, c.turn_id, "x" * 20001, cols, ())
    with pytest.raises(GatewayError, match="unauthorized"):
        await register_result(tx, cast(Any, "invalid"), c.user_id, c.turn_id, "SELECT 1", cols, ())


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("11:11-10")
async def test_agent_actual_native_results_and_final_deny(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, tx, registry = harness
    gate = AgentRows()
    old_row, old_val, old_fetch, old_execute = tx.fetchrow, tx.fetchval, tx.fetch, tx.execute

    async def fetchrow(sql: str, *args: Any) -> Any:
        if "JOIN df.zens_installations" in sql:
            return await gate.fetchrow(sql, *args)
        return await old_row(sql, *args)

    async def fetchval(sql: str, *args: Any) -> Any:
        if "pg_advisory_xact_lock" in sql or "agent_result_watermarks" in sql:
            return await gate.fetchval(sql, *args)
        if "df.agent_results" in sql:
            return gate.codes.get(args[3])
        return await old_val(sql, *args)

    async def fetch(sql: str, *args: Any) -> Any:
        if "source_datasets::text" in sql:
            return await gate.fetch(sql, *args)
        return await old_fetch(sql, *args)

    async def execute(sql: str, *args: Any) -> str:
        if "INSERT INTO df.agent_results" in sql:
            return await gate.execute(sql, *args)
        return await old_execute(sql, *args)

    monkeypatch.setattr(tx, "fetchrow", fetchrow)
    monkeypatch.setattr(tx, "fetchval", fetchval)
    monkeypatch.setattr(tx, "fetch", fetch)
    monkeypatch.setattr(tx, "execute", execute)
    c = caller()
    r1 = await service.execute_agent(c, "SELECT id FROM raw.orders")
    assert r1.result_code == "r1" and r1.rows == ((1,),)
    r2 = await service.execute_agent(c, "SELECT id FROM result.r1")
    assert r2.result_code == "r2" and r2.rows == ((1,),)
    assert "sql_query" in tx.audit[-1]
    with pytest.raises(GatewayError, match="unauthorized"):
        await service.execute_agent(replace(c, tool="api_fetch"), "SELECT 1")
    original = registry.runtime.engine.query

    async def revoke(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        assert gate.row is not None
        gate.row["scopes"] = ["openid"]
        return result

    monkeypatch.setattr(registry.runtime.engine, "query", revoke)
    with pytest.raises(GatewayError, match="permission_denied"):
        await service.execute_agent(c, "SELECT id FROM raw.orders")
    assert len(gate.inserts) == 2 and "denied" in tx.audit[-1]


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("11:11-10")
async def test_snapshot_warning_and_missing_ref() -> None:
    rows = AgentRows()
    tx = cast(Tx, rows)
    c = caller()
    did, old, new = str(uuid4()), str(uuid4()), str(uuid4())
    assert not await result_snapshots_changed(tx, c.tenant_id, c.user_id, c.turn_id, (), {})
    await register_result(
        tx,
        c.tenant_id,
        c.user_id,
        c.turn_id,
        "SELECT 1",
        ({"name": "x", "type": "INTEGER"},),
        ({"dataset_id": did, "snapshot_id": old},),
    )
    assert not await result_snapshots_changed(
        tx, c.tenant_id, c.user_id, c.turn_id, ("r1",), {did: old}
    )
    assert await result_snapshots_changed(
        tx, c.tenant_id, c.user_id, c.turn_id, ("r1",), {did: new}
    )
    with pytest.raises(GatewayError, match="dataset_not_found"):
        await result_snapshots_changed(tx, c.tenant_id, c.user_id, c.turn_id, ("r2",), {})
    await register_result(
        tx,
        c.tenant_id,
        c.user_id,
        c.turn_id,
        "SELECT 1",
        ({"name": "x", "type": "INTEGER"},),
        ({"dataset_id": did, "snapshot_id": None},),
    )
    assert not await result_snapshots_changed(
        tx, c.tenant_id, c.user_id, c.turn_id, ("r2",), {did: new}
    )
    await register_result(
        tx,
        c.tenant_id,
        c.user_id,
        c.turn_id,
        "SELECT 1",
        ({"name": "x", "type": "INTEGER"},),
        ({"dataset_id": did},),
    )
    assert await result_snapshots_changed(
        tx, c.tenant_id, c.user_id, c.turn_id, ("r3",), {did: new}
    )


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("11:11-10")
async def test_dedup_ctes_and_depth_bound_real_gateway(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
) -> None:
    service, tx, _ = harness
    # More than 20 references to the same unique result is legal and should be
    # only one generated CTE/metadata lookup and one physical source binding.
    sql = " UNION ALL ".join(["SELECT id FROM result.r1"] * 21)
    expanded, refs = await expand_results(cast(Tx, tx), sql, TENANT, USER, tx.turn, "agent")
    assert refs == ("r1",)
    assert expanded.count('"__df_result_r1" AS (') == 1
    result = await service.execute(P, sql, uuid4(), channel="agent", turn_id=tx.turn)
    assert result.row_count == 21 and set(result.rows) == {(1,)}
    with pytest.raises(GatewayError, match="reserved_name"):
        await service.execute(
            P,
            "WITH __df_result_r1 AS (SELECT 1) SELECT * FROM __df_result_r1",
            uuid4(),
            channel="agent",
            turn_id=tx.turn,
        )
    tx.refs["r1"] = "WITH x AS (SELECT id FROM raw.orders) SELECT id FROM x"
    result = await service.execute(
        P,
        "WITH x AS (SELECT 999 AS id) SELECT r.id,x.id AS other FROM result.r1 r CROSS JOIN x",
        uuid4(),
        channel="agent",
        turn_id=tx.turn,
    )
    assert result.rows == ((1, 999),)
    for i in range(2, 7):
        tx.refs[f"r{i}"] = f"SELECT id FROM result.r{i - 1}"  # noqa: S608
    with pytest.raises(GatewayError, match="too_complex"):
        await expand_results(
            cast(Tx, tx),
            "SELECT id FROM result.r1 UNION ALL SELECT id FROM result.r6",
            TENANT,
            USER,
            tx.turn,
            "agent",
        )
    tx.refs["r1"] = "WITH __df_result_r1 AS(SELECT 1) SELECT * FROM __df_result_r1"
    with pytest.raises(GatewayError, match="reserved_name"):
        await expand_results(
            cast(Tx, tx), "SELECT * FROM result.r1", TENANT, USER, tx.turn, "agent"
        )
