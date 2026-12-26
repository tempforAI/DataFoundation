"""Metadata-only action binding proof branches; native action tests are separate."""

from __future__ import annotations

import json
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.actions.params import ActionFailure
from datafoundation.actions.target_guard import current_target
from datafoundation.store import Tx

SOURCE, OBJECT, DATASET, COLUMN, DISCOVERY = (UUID(int=i) for i in range(1, 6))

NATIVE = {
    "driver": "postgresql",
    "system_identifier": "123",
    "database_oid": 1,
    "relation_oid": 2,
    "config_version": 1,
}


class Recording:
    def __init__(self) -> None:
        self.obj: dict[str, Any] | None = {
            "id": OBJECT,
            "primary_key": ["id"],
            "object_kind": "table",
            "table_engine": "",
            "native_identity": json.dumps(NATIVE),
        }
        self.observed = [{"name": "id", "logical_type": "integer", "native_type": "integer"}]
        self.row = {
            "id": DATASET,
            "origin": "table",
            "schema_drift": None,
            "upstream_deleted": False,
            "required_filters": [],
            "physical": json.dumps(
                {
                    "schema": "public",
                    "table": "orders",
                    "config_version": 1,
                    "discovery_id": str(DISCOVERY),
                    "native_identity": NATIVE,
                }
            ),
        }
        self.rows = [self.row]
        self.cols = [
            {
                "id": COLUMN,
                "name": "id",
                "source_column": "id",
                "logical_type": "integer",
                "engine_type": "INTEGER",
                "sensitivity": "internal",
                "removed_at": None,
                "sensitivity_pending": False,
                "suspected_credential": False,
                "is_system": False,
            }
        ]

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        assert "NOT d.truncated" in sql and "ORDER BY seq DESC LIMIT 1" in sql
        return self.obj

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "source_object_columns" in sql:
            return self.observed
        if "FROM df.datasets" in sql:
            return self.rows
        if "FROM df.source_discoveries" in sql:
            return []
        return self.cols


@pytest.mark.asyncio
async def test_registered_target_requires_current_complete_binding_and_mapped_columns() -> None:
    r = Recording()

    async def check() -> Any:
        return await current_target(cast(Tx, r), SOURCE, SOURCE, 1, "public", "orders")

    assert len((await check())[2]) == 1
    r.obj = None
    with pytest.raises(ActionFailure, match="action_sql_forbidden"):
        await check()
    r.obj = {"id": OBJECT, "primary_key": ["id"], "native_identity": json.dumps(NATIVE)}
    observed = r.observed
    r.observed = []
    with pytest.raises(ActionFailure, match="action_sql_forbidden"):
        await check()
    r.observed = observed
    for key, value in (
        ("origin", "view_sql"),
        ("schema_drift", {"reason": "changed"}),
        ("upstream_deleted", True),
        ("physical", '{"schema":"public","table":"orders"}'),
        (
            "physical",
            json.dumps(
                {
                    "schema": "public",
                    "table": "orders",
                    "config_version": 2,
                    "discovery_id": str(DISCOVERY),
                    "native_identity": NATIVE,
                }
            ),
        ),
        (
            "physical",
            json.dumps(
                {
                    "schema": "public",
                    "table": "orders",
                    "config_version": 1,
                    "discovery_id": "invalid",
                }
            ),
        ),
    ):
        previous = r.row[key]
        r.row[key] = value
        with pytest.raises(ActionFailure, match="action_changed"):
            await check()
        r.row[key] = previous
    for key, value in (
        ("removed_at", "old"),
        ("is_system", True),
        ("logical_type", "string"),
        ("engine_type", "BIGINT"),
        ("source_column", "unknown"),
    ):
        previous = r.cols[0][key]
        r.cols[0][key] = value
        with pytest.raises(ActionFailure, match="action_changed"):
            await check()
        r.cols[0][key] = previous
    r.cols *= 2
    with pytest.raises(ActionFailure, match="action_changed"):
        await check()
    r.cols = r.cols[:1] * 10001
    with pytest.raises(ActionFailure, match="action_changed"):
        await check()
    r.rows *= 2001
    with pytest.raises(ActionFailure, match="action_changed"):
        await check()
