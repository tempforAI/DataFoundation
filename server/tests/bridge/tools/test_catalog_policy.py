from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.bridge.tools import catalog as module
from datafoundation.bridge.tools.catalog import Catalog
from datafoundation.bridge.tools.result import ToolError
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.policy.decision import ColumnSpec, DatasetSpec, PolicyError, PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx


class Gate:
    def __init__(self) -> None:
        self.tenant, self.user = uuid4(), uuid4()
        self.ds = DatasetSpec(
            self.tenant,
            uuid4(),
            "raw",
            "orders",
            "lake",
            (
                ColumnSpec(uuid4(), "code", "code", "VARCHAR", "public"),
                ColumnSpec(uuid4(), "masked_phone", "masked_phone", "VARCHAR", "masked"),
                ColumnSpec(uuid4(), "secret_col", "secret_col", "VARCHAR", "secret"),
            ),
        )
        self.clone = replace(self.ds, id=uuid4(), name="orders_2")
        self.snapshot = Snapshot(
            PolicyPrincipal(
                self.tenant, "member", "agent", user_id=self.user, account_role="owner"
            ),
            (),
            (self.ds, self.clone),
        )
        self.calls = 0
        self.change = False
        self.unavailable = False
        self.action_id = uuid4()
        self.action_change = False
        self.action_reads = 0
        self.endpoints: object = [
            {
                "key": "read",
                "params": {
                    "type": "object",
                    "properties": {"sku": {"type": "string", "default": "private"}},
                    "required": ["sku"],
                },
            }
        ]

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == self.tenant
        yield cast(Tx, self)

    async def fetch(self, sql: str) -> list[dict[str, Any]]:
        if "df.actions" in sql:
            self.action_reads += 1
            return [
                {
                    "id": self.action_id,
                    "key": "ship",
                    "name": "Ship",
                    "description": "订单发货",
                    "source_name": "fixture",
                    "params_schema": {
                        "properties": {"secret": {"type": "string", "default": "private"}}
                    },
                    "version": 2 if self.action_change and self.action_reads > 1 else 1,
                }
            ]
        if "df.datasets" in sql:
            return [
                {"id": ds.id, "label": "订单", "description": "维护订单"}
                for ds in (self.ds, self.clone)
            ]
        return [
            {
                "id": c.id,
                "label": "",
                "description": "业务含义",
                "logical_type": "string",
                "is_system": False,
            }
            for ds in (self.ds, self.clone)
            for c in ds.columns
        ]

    async def fetchrow(self, sql: str, *args: object) -> dict[str, Any]:
        return {"endpoint": "read", "endpoints": self.endpoints}

    async def snap(self, tx: Tx, tenant: UUID, user: UUID, channel: str) -> Snapshot:
        assert tenant == self.tenant and user == self.user and channel == "agent"
        self.calls += 1
        if self.unavailable:
            raise PolicyError("organization unavailable")
        if self.change and self.calls % 2 == 0:
            return replace(
                self.snapshot, principal=replace(self.snapshot.principal, policy_version=123)
            )
        return self.snapshot


@pytest.mark.asyncio
async def test_catalog_real_decisions_and_changed_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    g = Gate()
    monkeypatch.setattr(module, "load_snapshot_tx", g.snap)
    c = Catalog(cast(Database, g), SYSTEM_CLOCK)
    catalog = await c.call(g.tenant, g.user, "catalog_search", {"query": "订单", "limit": 1})
    assert len(catalog.datasets) == 1 and "raw.orders" in catalog.text
    empty = await c.call(g.tenant, g.user, "catalog_search", {"query": "not found"})
    assert empty.datasets == ()
    ambiguous = await c.call(g.tenant, g.user, "dataset_describe", {"dataset": "订单"})
    assert "候选" in ambiguous.text and len(ambiguous.datasets) == 2
    result = await c.call(g.tenant, g.user, "dataset_describe", {"dataset": "raw.orders"})
    assert "masked_phone" in result.text and "脱敏" in result.text
    assert "secret_col" not in result.text
    for dataset, columns in [("missing", []), ("raw.orders", ["secret_col"])]:
        with pytest.raises(ToolError, match="dataset_not_found"):
            await c.call(
                g.tenant, g.user, "dataset_describe", {"dataset": dataset, "columns": columns}
            )
    g.snapshot = replace(g.snapshot, principal=replace(g.snapshot.principal, account_role="member"))
    with pytest.raises(ToolError, match="dataset_not_found"):
        await c.call(g.tenant, g.user, "dataset_describe", {"dataset": "raw.orders"})
    g.snapshot = replace(g.snapshot, principal=replace(g.snapshot.principal, account_role="owner"))
    g.calls = 0
    g.change = True
    with pytest.raises(ToolError, match="org_snapshot_stale"):
        await c.call(g.tenant, g.user, "dataset_describe", {"dataset": "raw.orders"})
    g.unavailable = True
    with pytest.raises(ToolError, match="org_snapshot_stale"):
        await c.call(g.tenant, g.user, "dataset_describe", {"dataset": "raw.orders"})


@pytest.mark.asyncio
async def test_action_and_api_catalog_metadata_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    g = Gate()
    monkeypatch.setattr(module, "load_snapshot_tx", g.snap)
    c = Catalog(cast(Database, g), SYSTEM_CLOCK)
    query = {"query": "Ship", "kinds": ["action"]}
    hidden = await c.call(g.tenant, g.user, "catalog_search", query)
    assert "动作 ship" not in hidden.text
    found = await c.call(g.tenant, g.user, "catalog_search", query, actions_enabled=True)
    assert "动作 ship" in found.text and "secret: string" in found.text
    assert "private" not in found.text and found.datasets == ()
    g.action_change = True
    g.action_reads = 0
    with pytest.raises(ToolError, match="org_snapshot_stale"):
        await c.call(g.tenant, g.user, "catalog_search", query, actions_enabled=True)
    g.action_change = False
    g.ds = replace(g.ds, kind="api")
    g.snapshot = replace(g.snapshot, datasets=(g.ds,))
    description = await c.call(
        g.tenant, g.user, "dataset_describe", {"dataset": "raw.orders"}, api_enabled=True
    )
    assert "sku: string 必填" in description.text and "private" not in description.text
    invalid_endpoints: list[object] = ["{broken", {}, [{}], [{"key": "read", "params": {}}]]
    for raw in invalid_endpoints:
        g.endpoints = raw
        description = await c.call(
            g.tenant, g.user, "dataset_describe", {"dataset": "raw.orders"}, api_enabled=True
        )
        assert "声明参数" not in description.text
    assert (
        module._params(
            {"properties": {"bad key": {"type": "string"}, "x": {"type": "unknown"}, "y": 12}}
        )
        == ""
    )
    assert module._params("{broken") == ""
