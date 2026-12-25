"""Recording metadata mutations and exact version-bound API review."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.connect import catalog_mutations
from datafoundation.connect.http import dataset_routes, datasets
from datafoundation.connect.http.dataset_routes import ColumnChange, ColumnsBody, DatasetReview
from datafoundation.connect.http.datasets import endpoint_binding, field_types, register_endpoints
from datafoundation.connect.repository import SourceConflict
from datafoundation.policy.decision import (
    ColumnSpec,
    DatasetSpec,
    PolicyPrincipal,
)
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx
from datafoundation.tenancy.principal import Principal

TENANT, USER, SOURCE, DATASET, COLUMN, OTHER = (UUID(int=i) for i in range(1, 7))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
FIELD = {"name": "value", "type": "string", "path": "$.value"}
ENDPOINT = {
    "key": "read",
    "name": "Read",
    "method": "GET",
    "path": "/read",
    "fields": [FIELD],
    "realtime": {"enabled": True},
}
SPEC = {
    "spec_version": 1,
    "base_url": "https://example.test",
    "auth": {"type": "none"},
    "test_endpoint": "read",
    "read_endpoints": [ENDPOINT],
}
P = cast(
    Principal, SimpleNamespace(tenant_id=TENANT, user_id=USER, name="Owner", has=lambda _: True)
)
DS = DatasetSpec(
    TENANT,
    DATASET,
    "fixture",
    "read",
    "api",
    (ColumnSpec(COLUMN, "value", "value", "VARCHAR", "masked"),),
)
SNAP = Snapshot(
    PolicyPrincipal(TENANT, "member", "web", user_id=USER, account_role="owner"), (), (DS,)
)
COLUMN_ROW = {
    "id": COLUMN,
    "name": "value",
    "label": "",
    "description": "",
    "logical_type": "string",
    "engine_type": "VARCHAR",
    "nullable": True,
    "semantic_type": None,
    "sensitivity": "masked",
    "sensitivity_pending": True,
    "sensitivity_auto_raised": False,
    "mask_fn": None,
    "is_system": False,
    "suspected_credential": False,
    "deprecated": False,
    "removed_at": None,
    "ordinal": 1,
}


class Recording:
    def __init__(self) -> None:
        self.previous: list[dict[str, Any]] = []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.insert: UUID | None = DATASET
        self.classification = {**COLUMN_ROW}
        self.row: Any = {
            "id": DATASET,
            "space": "fixture",
            "name": "read",
            "label": "Read",
            "description": "",
            "row_meaning": "",
            "kind": "api",
            "storage": None,
            "origin": "endpoint",
            "primary_key": [],
            "required_filters": [],
            "row_estimate": None,
            "quality_status": "unknown",
            "upstream_deleted": False,
            "created_at": NOW,
            "updated_at": NOW,
            "sid": SOURCE,
            "skey": "fixture",
            "sname": "Source",
            "owner_id": USER,
            "owner_name": "Owner",
            "lifecycle": "enabled",
            "config_version": 1,
            "connectivity_config_version": 1,
            "connectivity_status": "ok",
            "config": json.dumps(SPEC),
            "physical": json.dumps(endpoint_binding(SPEC, 1, "read")),
            "schema_drift": None,
            "api_has_required_params": False,
            "last_loaded_at": None,
            "last_snapshot_id": None,
        }

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        if "df.feature_grants" in sql:
            return []
        if "df.datasets" in sql:
            return self.previous
        if "df.dataset_columns" in sql:
            return [self.classification]
        raise AssertionError(sql)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        return self.row

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "INSERT INTO df.datasets" in sql:
            return self.insert
        return NOW

    async def execute(self, sql: str, *args: Any) -> None:
        self.calls.append((sql, args))
        if "UPDATE df.dataset_columns SET label" in sql:
            self.classification.update(
                label=args[1],
                description=args[2],
                semantic_type=args[3],
                sensitivity=args[4],
                mask_fn=args[5],
                sensitivity_pending=args[6],
            )


class DB:
    def __init__(self, tx: Recording) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Recording]:
        assert tenant == TENANT
        yield self.tx


@pytest.mark.parametrize(
    "typ,native",
    [
        ("string", "VARCHAR"),
        ("integer", "BIGINT"),
        ("float", "DOUBLE"),
        ("boolean", "BOOLEAN"),
        ("date", "DATE"),
        ("timestamp", "TIMESTAMP"),
        ("timestamptz", "TIMESTAMPTZ"),
        ("json", "JSON"),
        ("decimal", "DECIMAL(38,4)"),
    ],
)
def test_types(typ: str, native: str) -> None:
    assert field_types({"type": typ, "scale": 4})[1] == native


def test_binding_and_unknown_type() -> None:
    assert (
        endpoint_binding(SPEC, 1, "read")["config_sha256"]
        == endpoint_binding(dict(reversed(list(SPEC.items()))), 1, "read")["config_sha256"]
    )
    assert endpoint_binding(SPEC, 2, "read") != endpoint_binding(SPEC, 1, "read")
    with pytest.raises(SourceConflict):
        field_types({"type": "unknown"})


@pytest.mark.asyncio
async def test_registration_refresh_and_retirement(monkeypatch: pytest.MonkeyPatch) -> None:
    tx = Recording()

    async def audit(*args: Any, **kwargs: Any) -> None:
        tx.calls.append(("audit", (kwargs["action"],)))

    monkeypatch.setattr(datasets, "record", audit)
    source = {"config_version": 1, "key": "fixture"}
    await register_endpoints(cast(Tx, tx), TENANT, SOURCE, USER, source, SPEC)
    assert any(
        "INSERT INTO df.dataset_columns" in sql and args[-1] == "internal" for sql, args in tx.calls
    )
    tx.insert = None
    with pytest.raises(SourceConflict, match="dataset_name_taken"):
        await register_endpoints(cast(Tx, tx), TENANT, SOURCE, USER, source, SPEC)
    tx.previous = [
        {
            "id": DATASET,
            "name": "read",
            "physical": json.dumps(endpoint_binding(SPEC, 1, "read")),
            "upstream_deleted": False,
            "schema_drift": None,
        }
    ]
    tx.calls.clear()
    await register_endpoints(cast(Tx, tx), TENANT, SOURCE, USER, source, SPEC)
    assert not any("INSERT INTO df.dataset_columns" in sql for sql, args in tx.calls)
    await register_endpoints(
        cast(Tx, tx), TENANT, SOURCE, USER, {**source, "config_version": 2}, SPEC
    )
    assert any("_df_retired_" in sql for sql, args in tx.calls)
    assert any(
        "INSERT INTO df.dataset_columns" in sql and args[-1] == "secret" for sql, args in tx.calls
    )
    await register_endpoints(
        cast(Tx, tx), TENANT, SOURCE, USER, source, {**SPEC, "read_endpoints": []}
    )
    assert any("http_endpoint_removed" in sql for sql, args in tx.calls)
    tx.previous *= 2
    with pytest.raises(SourceConflict, match="dataset_name_taken"):
        await register_endpoints(cast(Tx, tx), TENANT, SOURCE, USER, source, SPEC)


@pytest.fixture
def review(monkeypatch: pytest.MonkeyPatch) -> tuple[DatasetReview, Recording]:
    tx = Recording()

    async def active(*args: Any) -> None:
        pass

    async def load(*args: Any) -> Snapshot:
        return SNAP

    async def audit(*args: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(dataset_routes, "_active", active)
    monkeypatch.setattr(dataset_routes, "load_snapshot_tx", load)
    monkeypatch.setattr(catalog_mutations, "record", audit)
    monkeypatch.setattr(datasets, "record", audit)
    return DatasetReview(cast(Database, DB(tx))), tx


@pytest.mark.asyncio
async def test_review_version_and_explicit_approval(
    review: tuple[DatasetReview, Recording],
) -> None:
    svc, tx = review
    view = await svc.view(P, DATASET)
    assert view.source_config_version == 1 and view.columns[0].sensitivity_pending
    update = ColumnsBody(
        source_config_version=1,
        columns=[ColumnChange(name="value", sensitivity="internal", confirm_sensitivity=True)],
    )
    approval = await svc.update(P, DATASET, update)
    assert not approval.columns[0].sensitivity_pending
    assert approval.columns[0].sensitivity == "internal"
    assert (await svc.refresh(P, DATASET)).id == DATASET
    for body in (
        update.model_copy(update={"source_config_version": 2}),
        update.model_copy(update={"columns": [ColumnChange(name="missing")]}),
        update.model_copy(
            update={"columns": [ColumnChange(name="value"), ColumnChange(name="value")]}
        ),
        update.model_copy(
            update={
                "columns": [
                    ColumnChange(name="value", semantic_type="id_card", sensitivity="internal")
                ]
            }
        ),
        update.model_copy(update={"columns": [ColumnChange(name="value", label=None)]}),
    ):
        with pytest.raises(SourceConflict):
            await svc.update(P, DATASET, body)
    tx.classification["suspected_credential"] = True
    with pytest.raises(SourceConflict, match="grant_exceeds_own"):
        await svc.update(P, DATASET, update)
    tx.row["connectivity_status"] = "failed"
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await svc.refresh(P, DATASET)
    tx.row = None
    with pytest.raises(SourceConflict, match="dataset_not_found"):
        await svc.view(P, DATASET)
