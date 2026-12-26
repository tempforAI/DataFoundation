"""Typed route contracts and pure metadata review boundaries."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import FastAPI
from sqlglot import exp

from datafoundation.ai.catalog_routes import router as catalog_router
from datafoundation.ai.catalog_rules import Column, catalog_candidate
from datafoundation.ai.catalog_service import CATALOG_SCHEMA, CatalogService, Meta, _identity
from datafoundation.ai.connect_routes import router as connect_router
from datafoundation.ai.errors import AiError
from datafoundation.ai.schema import check_schema
from datafoundation.policy.decision import (
    ColumnRule,
    ColumnSpec,
    DatasetSpec,
    Decision,
    PolicyPrincipal,
)
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Tx
from datafoundation.tenancy.principal import Principal

TENANT, USER, DATASET, COL = (UUID(int=i) for i in range(1, 5))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = cast(
    Principal, SimpleNamespace(tenant_id=TENANT, user_id=USER, name="Owner", has=lambda _: True)
)
DS = DatasetSpec(
    TENANT,
    DATASET,
    "raw",
    "fixture",
    "lake",
    (ColumnSpec(COL, "name", "name", "VARCHAR", "masked"),),
)
SNAP = Snapshot(
    PolicyPrincipal(TENANT, "member", "web", user_id=USER, account_role="owner"), (), (DS,)
)
COLUMN = {
    "id": COL,
    "name": "name",
    "source_column": "name",
    "engine_type": "VARCHAR",
    "logical_type": "string",
    "semantic_type": "name",
    "sensitivity": "masked",
    "suspected_credential": False,
}
META = Meta(
    {"id": DATASET, "space": "raw", "name": "fixture", "physical": "{}"},
    (COLUMN,),
    SNAP,
    DS,
    Decision(True, True, exp.true(), {COL: ColumnRule.VISIBLE}),
    frozenset({"df.dataset.manage", "df.policy.manage"}),
)


def test_typed_routes_and_catalog_schema() -> None:
    app = FastAPI()
    app.include_router(connect_router)
    app.include_router(catalog_router)
    schema = app.openapi()
    assert "/api/v1/ai/connect/api-spec" in schema["paths"]
    assert "/api/v1/catalog/suggestions/decide" in schema["paths"]
    assert schema["components"]["schemas"]["TrialBody"]["properties"]["credentials"]
    check_schema(CATALOG_SCHEMA)
    assert (
        catalog_candidate("fixture", (Column("name", "VARCHAR"),))["columns"][0]["name"] == "name"
    )
    binding = _identity(META, COLUMN, "old")
    assert binding["column_id"] == str(COL) and "physical" not in binding


class Recording:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> None:
        self.calls.append((sql, args))

    async def fetchval(self, *args: Any) -> datetime:
        return NOW


@pytest.mark.asyncio
async def test_explicit_approval_constraints() -> None:
    raw = Recording()
    tx = cast(Tx, raw)
    await CatalogService._apply(tx, P, META, COLUMN, "label", "before", "设备名称")
    assert raw.calls[-1][1] == (COL, "设备名称")
    await CatalogService._apply(tx, P, META, None, "description", "", "bounded")
    assert raw.calls[-1][1] == (DATASET, "bounded")
    for field, value in (
        ("label", "x" * 51),
        ("label", "token=DO-NOT-COPY"),
        ("semantic_type", "money"),
        ("semantic_type", "id_card"),
        ("sensitivity", "bogus"),
        ("unknown", "x"),
    ):
        with pytest.raises(AiError):
            await CatalogService._apply(tx, P, META, COLUMN, field, "masked", value)
    await CatalogService._apply(tx, P, META, COLUMN, "sensitivity", "masked", "public")
    with pytest.raises(AiError, match="grant_exceeds_own"):
        await CatalogService._apply(
            tx, P, META, {**COLUMN, "suspected_credential": True}, "sensitivity", "secret", "public"
        )
