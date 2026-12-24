from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlglot import exp

from datafoundation.actions import backend as module
from datafoundation.actions.backend import ProductionBackend
from datafoundation.actions.params import ActionFailure
from datafoundation.actions.runs import Caller, Outcome, Preview
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect.action_postgres import NativeResult
from datafoundation.connect.http.action import HttpOutcome
from datafoundation.policy.decision import ColumnRule, PolicyError
from datafoundation.store import Database, Tx
from tests.support.env import base_env

TENANT, USER, ACTION, SOURCE, DATASET = (UUID(int=i) for i in range(1, 6))
CALLER = Caller(TENANT, USER, "web", uuid4())
SETTINGS = load_settings(base_env(), Role.SERVER)
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"x": {"type": "string", "maxLength": 20, "x-df-sensitive": True}},
}


class Memory:
    def __init__(self) -> None:
        self.target = {"kind": "http", "write_endpoint": "send"}
        self.source = {
            "id": SOURCE,
            "type": "http_api",
            "config": "{}",
            "credential_version": 1,
            "config_version": 1,
            "allow_actions": True,
            "lifecycle": "enabled",
            "action_version": 1,
            "enabled": True,
            "agent_enabled": True,
            "target": json.dumps(self.target),
            "params_schema": json.dumps(SCHEMA),
        }
        self.allowed = True
        self.stale = False
        self.metadata = True
        self.datasets: list[dict[str, Any]] = []
        self.columns = [{"name": "id"}, {"name": "status"}]
        self.decision = SimpleNamespace(allowed=True, rows=exp.true(), cols={})
        self.snapshot = SimpleNamespace(principal=object(), grants=[], datasets=[])

    def action(self) -> dict[str, Any]:
        return {
            "id": ACTION,
            "source_id": SOURCE,
            "version": 1,
            "source_config_version": 1,
            "target": json.dumps(self.target),
            "params_schema": json.dumps(SCHEMA),
            "max_affected_rows": 1,
            "timeout_seconds": 10,
        }

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return datetime(2026, 12, 24, tzinfo=UTC)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "FROM df.sources" in sql:
            return self.source
        if "FROM df.source_objects" in sql:
            return (
                {"id": DATASET, "primary_key": ["id"], "table_engine": "", "object_kind": "table"}
                if self.metadata
                else None
            )
        raise AssertionError(sql)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "tenant_egress_rules" in sql:
            return [{"kind": "allow", "host": "fixture.test", "cidr": None}]
        if "source_object_columns" in sql:
            return self.columns
        if "FROM df.datasets" in sql:
            return self.datasets
        raise AssertionError(sql)


class DB:
    def __init__(self, tx: Memory) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Memory]:
        assert tenant == TENANT
        yield self.tx


class HTTP:
    result = HttpOutcome("succeeded", http_status=200)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def preview(self, *args: Any) -> None:
        pass

    async def execute(self, *args: Any) -> HttpOutcome:
        return self.result


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> tuple[ProductionBackend, Memory]:
    tx = Memory()

    async def load(*args: Any) -> Any:
        if tx.stale:
            raise PolicyError("fixture")
        return tx.snapshot

    async def slots(*args: Any) -> dict[str, Secret]:
        return {"token": Secret("fixture")}

    async def password(*args: Any) -> Secret:
        return Secret("fixture")

    monkeypatch.setattr(module, "load_snapshot_tx", load)
    monkeypatch.setattr(module, "decide_resource", lambda *args: tx.allowed)
    monkeypatch.setattr(module, "_load_slots", slots)
    monkeypatch.setattr(module, "load_password", password)
    monkeypatch.setattr(module, "HttpAction", HTTP)
    monkeypatch.setattr(module, "decide", lambda *args: tx.decision)
    return ProductionBackend(cast(Database, DB(tx)), SETTINGS), tx


@pytest.mark.req("06:C-36")
@pytest.mark.asyncio
async def test_concrete_http_backend_rechecks_current_source(
    setup: tuple[ProductionBackend, Memory],
) -> None:
    backend, tx = setup
    action = tx.action()
    assert await backend.preview(action, {"x": "fixture"}, CALLER, cast(Tx, tx)) == Preview(None)
    assert await backend.execute(action, {"x": "fixture"}, None, "key", CALLER) == Outcome(
        "succeeded", http_status=200
    )
    tx.source["config_version"] = 2
    assert (await backend.execute(action, {}, None, "key", CALLER)).code == "action_changed"
    tx.source["config_version"] = 1
    tx.source["lifecycle"] = "disabled"
    assert (await backend.execute(action, {}, None, "key", CALLER)).code == "source_disabled"
    tx.source["lifecycle"] = "enabled"
    tx.allowed = False
    assert (await backend.execute(action, {}, None, "key", CALLER)).code == "permission_denied"
    tx.allowed = True
    tx.stale = True
    with pytest.raises(ActionFailure, match="permission_denied"):
        await backend.preview(action, {}, CALLER, cast(Tx, tx))
    tx.stale = False
    tx.source["type"] = "file"
    assert (
        await backend.execute(action, {}, None, "key", CALLER)
    ).code == "source_type_unsupported"


@pytest.mark.req("06:C-32")
@pytest.mark.asyncio
async def test_concrete_sql_metadata_and_preview_redaction(
    setup: tuple[ProductionBackend, Memory], monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, tx = setup
    tx.target = {
        "kind": "sql",
        "target_table": "sales.orders",
        "statement": "UPDATE sales.orders SET status=:x WHERE id=1",
        "where_mode": "bounded",
    }
    tx.source.update(
        type="postgresql",
        target=json.dumps(tx.target),
        config=json.dumps(
            {
                "host": "fixture.test",
                "database": "sales",
                "username": "reader",
                "sslmode": "disable",
            }
        ),
    )
    result = NativeResult(
        "succeeded", 1, preview_rows=({"id": 1, "status": {"before": "old", "after": "fixture"}},)
    )

    async def native(*args: Any, **kwargs: Any) -> NativeResult:
        return result

    monkeypatch.setattr(module, "execute_postgres_action", native)
    action = tx.action()
    p = await backend.preview(action, {"x": "fixture"}, CALLER, cast(Tx, tx))
    assert p.rows == ({"id": 1, "status": {"before": "old", "after": "***"}},)
    assert (await backend.execute(action, {"x": "fixture"}, 1, "key", CALLER)).status == "succeeded"
    tx.datasets = [{"id": DATASET}]
    assert (await backend.preview(action, {"x": "fixture"}, CALLER, cast(Tx, tx))).rows == ()
    cid, sid = uuid4(), uuid4()
    tx.snapshot.datasets = [
        SimpleNamespace(
            id=DATASET,
            columns=[
                SimpleNamespace(id=cid, physical="id"),
                SimpleNamespace(id=sid, physical="status"),
            ],
        )
    ]
    tx.decision.cols = {cid: ColumnRule.HIDDEN, sid: ColumnRule.MASK}
    assert (await backend.preview(action, {"x": "fixture"}, CALLER, cast(Tx, tx))).rows == (
        {"status": "***"},
    )
    tx.decision.rows = exp.false()
    assert (await backend.preview(action, {"x": "fixture"}, CALLER, cast(Tx, tx))).rows == ()
    tx.metadata = False
    with pytest.raises(ActionFailure, match="action_sql_forbidden"):
        await backend.preview(action, {}, CALLER, cast(Tx, tx))
    tx.metadata = True
    result = NativeResult("failed", code="action_preview_stale")
    assert (
        await backend.execute(action, {"x": "fixture"}, 1, "key", CALLER)
    ).code == "action_preview_stale"
