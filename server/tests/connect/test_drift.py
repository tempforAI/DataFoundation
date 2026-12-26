"""Schema drift state and privacy tests; live PG/source publication separately."""

from __future__ import annotations

import json
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.connect import drift
from datafoundation.jobs.errors import JobFailed
from datafoundation.store import Tx

TENANT, SOURCE, BATCH, OWNER, DATASET, OTHER, DROP, TYPE, OLD = (UUID(int=i) for i in range(1, 10))
DIFF = {
    "complete": True,
    "tables_removed": [],
    "columns_changed": [
        {
            "schema": "public",
            "table": "orders",
            "columns_added": ["new_private"],
            "columns_removed": ["old_private"],
            "types_changed": ["raw_internal"],
            "primary_key_changed": True,
        }
    ],
}


class Memory:
    def __init__(self) -> None:
        self.previous = {
            "reason": "source_schema_changed",
            "removed_column_ids": [str(OLD), "not-a-uuid", 123],
            "changed_type_column_ids": [],
            "table_removed": False,
        }
        self.datasets = [
            {
                "id": DATASET,
                "owner_id": OWNER,
                "schema_name": "public",
                "table_name": "orders",
            },
            {"id": OTHER, "owner_id": OWNER, "schema_name": "public", "table_name": "other"},
        ]
        self.columns = [
            {
                "id": DROP,
                "dataset_id": DATASET,
                "name": "alias_removed",
                "source_column": "old_private",
            },
            {"id": TYPE, "dataset_id": DATASET, "name": "raw_internal", "source_column": ""},
        ]
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        if "FROM df.datasets" in sql:
            assert args == (TENANT, SOURCE)
            return [dict(row, schema_drift=json.dumps(self.previous)) for row in self.datasets]
        assert "FROM df.dataset_columns" in sql
        assert args[0] == TENANT and DATASET in args[1]
        return [column for column in self.columns if column["dataset_id"] in args[1]]

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        assert args[0] == TENANT
        return "OK"


@pytest.mark.security
@pytest.mark.req("06:C-08")
def test_partial_change_and_removed_table() -> None:
    assert drift.changes({**DIFF, "complete": False}) == {}
    table = drift.changes(
        {"complete": True, "tables_removed": [("public", "orders")], "columns_changed": []}
    )
    assert table[("public", "orders")].table_removed
    assert drift.changes(DIFF)[("public", "orders")].primary_key_changed


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-08")
async def test_marks_only_source_aliases_and_does_not_leak_raw_metadata() -> None:
    memory = Memory()
    await drift.mark_drift(cast(Tx, memory), TENANT, SOURCE, BATCH, DIFF)
    removed = next(args for sql, args in memory.calls if "UPDATE df.dataset_columns" in sql)
    assert removed == (TENANT, DATASET, [DROP])
    updated = next(args for sql, args in memory.calls if "UPDATE df.datasets" in sql)
    details = json.loads(updated[2])
    assert updated[:2] == (TENANT, DATASET)
    assert details["removed_column_ids"] == sorted((str(DROP), str(OLD)))
    assert details["changed_type_column_ids"] == [str(TYPE)]
    assert details["columns_added"] and details["primary_key_changed"]
    assert "old_private" not in updated[2] and "raw_internal" not in updated[2]
    notify = next(args for sql, args in memory.calls if "INSERT INTO df.notifications" in sql)
    assert notify[:2] == (TENANT, OWNER)
    assert str(DATASET) in notify[2] and str(BATCH) in notify[4]
    assert len([sql for sql, _ in memory.calls if "UPDATE df.tenants" in sql]) == 1


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-08")
async def test_partial_and_unmatched_are_not_writes_and_bounds_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = Memory()
    tx = cast(Tx, memory)
    await drift.mark_drift(tx, TENANT, SOURCE, BATCH, {**DIFF, "complete": False})
    assert not memory.calls
    memory.datasets = memory.datasets[1:]
    await drift.mark_drift(tx, TENANT, SOURCE, BATCH, DIFF)
    assert len(memory.calls) == 1
    monkeypatch.setattr(drift, "MAX_DATASETS", 0)
    with pytest.raises(JobFailed, match="discovery_snapshot_limit"):
        await drift.mark_drift(tx, TENANT, SOURCE, BATCH, DIFF)
    monkeypatch.setattr(drift, "MAX_DATASETS", 10000)
    memory = Memory()
    monkeypatch.setattr(drift, "MAX_COLUMNS", 1)
    with pytest.raises(JobFailed, match="discovery_snapshot_limit"):
        await drift.mark_drift(cast(Tx, memory), TENANT, SOURCE, BATCH, DIFF)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-08")
async def test_table_removal_all_registered_columns_but_no_resurrection() -> None:
    memory = Memory()
    memory.previous = {}
    await drift.mark_drift(
        cast(Tx, memory),
        TENANT,
        SOURCE,
        BATCH,
        {"complete": True, "tables_removed": [("public", "orders")], "columns_changed": []},
    )
    removed = next(args for sql, args in memory.calls if "UPDATE df.dataset_columns" in sql)
    assert set(removed[2]) == {DROP, TYPE}
    details = json.loads(next(args[2] for sql, args in memory.calls if "UPDATE df.datasets" in sql))
    assert details["table_removed"] and not details["changed_type_column_ids"]
    later = drift.drift_details(details, BATCH, drift.Change(columns_added=True), set(), set())
    assert later["table_removed"] and later["removed_column_ids"] == details["removed_column_ids"]
    with pytest.raises(JobFailed, match="discovery_snapshot_limit"):
        drift.drift_details(None, BATCH, drift.Change(), {UUID(int=i) for i in range(1001)}, set())


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-08")
async def test_current_complete_proves_missing_even_after_partial_previous() -> None:
    memory = Memory()
    memory.previous = {}
    current = {
        ("public", "orders"): frozenset({"raw_internal"}),
        ("public", "other"): frozenset({"id"}),
    }
    # Partial previous means no type/PK change inference. The actual current
    # complete catalog is independent proof the registered physical column is gone.
    await drift.mark_drift(
        cast(Tx, memory), TENANT, SOURCE, BATCH, {**DIFF, "complete": False}, current=current
    )
    details = json.loads(next(args[2] for sql, args in memory.calls if "UPDATE df.datasets" in sql))
    assert details["removed_column_ids"] == [str(DROP)]
    assert not details["changed_type_column_ids"] and not details["primary_key_changed"]
    memory.previous = details
    memory.columns[0]["removed_at"] = "already-removed"
    memory.calls.clear()
    await drift.mark_drift(
        cast(Tx, memory),
        TENANT,
        SOURCE,
        UUID(int=999),
        {**DIFF, "complete": False},
        current=current,
    )
    assert not any(
        "UPDATE" in sql or "INSERT" in sql
        for sql, _ in memory.calls
        if not sql.startswith("SELECT")
    )


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-08")
async def test_confirmed_native_identity_replacement_retires_but_unknown_does_not() -> None:
    from datafoundation.connect.native_identity import DatabaseIdentity, RelationIdentity

    memory = Memory()
    memory.previous = {}
    identity = RelationIdentity(DatabaseIdentity("123", 42), 5).bind(1)
    changed = RelationIdentity(DatabaseIdentity("123", 42), 6).bind(1)
    memory.datasets[0]["bound_native"] = identity.json()
    unchanged = {"complete": True, "tables_removed": [], "columns_changed": []}
    current = {
        ("public", "orders"): frozenset({"old_private", "raw_internal"}),
        ("public", "other"): frozenset({"id"}),
    }
    await drift.mark_drift(
        cast(Tx, memory),
        TENANT,
        SOURCE,
        BATCH,
        unchanged,
        current=current,
        current_identity={("public", "orders"): None},
    )
    assert not any(sql.startswith("UPDATE") for sql, _ in memory.calls)
    memory.calls.clear()
    await drift.mark_drift(
        cast(Tx, memory),
        TENANT,
        SOURCE,
        BATCH,
        unchanged,
        current=current,
        current_identity={("public", "orders"): changed},
    )
    removed = next(args for sql, args in memory.calls if "UPDATE df.dataset_columns" in sql)
    assert set(removed[2]) == {DROP, TYPE}
    details = json.loads(next(args[2] for sql, args in memory.calls if "UPDATE df.datasets" in sql))
    assert details["native_identity_changed"]
    assert "system_identifier" not in details and "relation_oid" not in details
