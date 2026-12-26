"""Deterministic branch checks complement real PG/Parquet catalog mutation gate."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import ValidationError

from datafoundation.connect import catalog_mutations as cm
from datafoundation.connect import catalog_read as cr
from datafoundation.connect.repository import SourceConflict
from datafoundation.engine.file_views import relative_file
from datafoundation.policy.decision import (
    ColumnSpec,
    DatasetSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
    decide,
)
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx
from datafoundation.tenancy.principal import Principal

TENANT, USER, DS, FILE, SOURCE, ID, NOTE = (UUID(int=i) for i in range(1, 8))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = cast(
    Principal, SimpleNamespace(tenant_id=TENANT, user_id=USER, name="fixture", has=lambda _: True)
)
COLUMNS = (
    ColumnSpec(ID, "id", "id", "BIGINT", "public"),
    ColumnSpec(NOTE, "note", "note", "VARCHAR", "masked"),
)
D = DatasetSpec(TENANT, DS, "raw", "fixture", "lake", COLUMNS)
DIRECT = DatasetSpec(TENANT, DS, "pg_demo", "fixture", "federated", COLUMNS)
OWNER = Snapshot(
    PolicyPrincipal(TENANT, "member", "web", user_id=USER, account_role="owner", policy_version=3),
    (),
    (D,),
)
MEMBER = Snapshot(
    PolicyPrincipal(TENANT, "member", "web", user_id=USER, policy_version=3), (), (D,)
)
NATIVE = {
    "driver": "postgresql",
    "system_identifier": "123",
    "database_oid": 1,
    "relation_oid": 2,
    "config_version": 1,
}
STAMP: dict[str, Any] = {"if_updated_at": NOW, "policy_version": 3}


class Recording:
    def __init__(self, root: Path) -> None:
        relative = relative_file(TENANT, SOURCE, FILE, "fixture")
        file = root / relative
        file.parent.mkdir(parents=True)
        file.write_bytes(b"isolated identity fixture")
        file.chmod(0o400)
        self.file = file
        self.row = {
            "id": DS,
            "kind": "lake",
            "storage": "file_snapshot",
            "origin": "upload",
            "source_id": None,
            "space": "raw",
            "name": "fixture",
            "physical": json.dumps({"file_version_id": str(FILE), "path": str(relative)}),
            "updated_at": NOW,
            "schema_drift": None,
            "upstream_deleted": False,
            "owner_id": USER,
            "primary_key": [],
            "required_filters": [],
            "label": "",
            "description": "",
            "row_meaning": "",
        }
        self.file_row: dict[str, Any] | None = {"id": FILE, "source_id": SOURCE}
        self.direct_row: dict[str, Any] | None = {
            "id": SOURCE,
            "native_identity": json.dumps(NATIVE),
        }
        self.features = True
        self.calls: list[str] = []
        self.columns = [
            {
                "id": ID,
                "name": "id",
                "label": "",
                "description": "",
                "semantic_type": None,
                "sensitivity": "public",
                "mask_fn": None,
                "sensitivity_pending": False,
                "suspected_credential": False,
                "removed_at": None,
                "is_system": False,
            }
        ]

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return NOW

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "df.file_versions" in sql:
            return self.file_row
        if "df.source_discoveries" in sql:
            return self.direct_row
        return self.row

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "FROM df.source_discoveries" in sql:
            return []
        if "feature_grants" in sql:
            return (
                [{"role_key": "member", "features": ["df.catalog.view", "df.dataset.manage"]}]
                if self.features
                else []
            )
        return self.columns

    async def execute(self, sql: str, *args: Any) -> None:
        self.calls.append(sql)


class DB:
    def __init__(self, tx: Recording) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Recording]:
        assert tenant == TENANT
        yield self.tx


@pytest.fixture
def fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[cm.CatalogMutation, Recording]:
    tx = Recording(tmp_path)

    async def active(*args: Any) -> None:
        pass

    async def snapshot(*args: Any) -> Snapshot:
        return OWNER

    async def audit(*args: Any, **kwargs: Any) -> None:
        tx.calls.append("audit")

    async def detail(*args: Any, **kwargs: Any) -> cr.DatasetDetail:
        return cr.DatasetDetail(
            id=DS,
            space="raw",
            name="fixture",
            full_name="raw.fixture",
            label="Fixture",
            description="",
            row_meaning="",
            kind="lake",
            storage="file_snapshot",
            origin="upload",
            source=None,
            primary_key=[],
            required_filters=[],
            api_only=False,
            owner=cr.CatalogMember(id=USER, name="Owner"),
            row_estimate=None,
            large_table=False,
            freshness=cr.CatalogFreshness(last_loaded_at=None, last_snapshot_id=None, stale=False),
            quality_status="unknown",
            schema_drift=None,
            upstream_deleted=False,
            my_actions=["discover", "manage"],
            created_at=NOW,
            updated_at=NOW,
            columns=[],
            policy_version=3,
        )

    monkeypatch.setattr(cm, "_active", active)
    monkeypatch.setattr(cm, "load_snapshot_tx", snapshot)
    monkeypatch.setattr(cm, "record", audit)
    monkeypatch.setattr(cr.CatalogRead, "detail", detail)
    return cm.CatalogMutation(cast(Database, DB(tx)), tmp_path), tx


def test_timestamp_shapes() -> None:
    assert cm.DatasetPatch(**STAMP, label="x").if_updated_at == NOW
    assert (
        cm.DatasetPatch.model_validate(
            {"if_updated_at": "2026-12-24T00:00:00Z", "policy_version": 3}
        ).if_updated_at
        == NOW
    )
    for raw in (None, 123, datetime(2026, 12, 24), "2026-12-24T00:00:00"):
        with pytest.raises(ValidationError):
            cm.DatasetPatch.model_validate({"if_updated_at": raw, "policy_version": 3})


@pytest.mark.asyncio
async def test_binding_and_permission_guards(
    fixture: tuple[cm.CatalogMutation, Recording], monkeypatch: pytest.MonkeyPatch
) -> None:
    m, tx = fixture
    actual = cast(Tx, tx)
    valid = cm.DatasetPatch(**STAMP, label="x")
    assert (await m.patch(P, DS, valid)).id == DS
    assert "audit" in tx.calls
    for options, code in (
        ({"label": None}, "validation_failed"),
        ({}, "validation_failed"),
        ({"name": "rename"}, "dataset_in_use"),
        ({"owner_id": FILE}, "validation_failed"),
        ({"primary_key": ["id"]}, "validation_failed"),
        ({"required_filters": ["missing"]}, "validation_failed"),
        ({"required_filters": ["id", "id"]}, "validation_failed"),
    ):
        with pytest.raises(SourceConflict, match=code):
            await m.patch(P, DS, cm.DatasetPatch(**STAMP, **options))
    assert (await m.patch(P, DS, cm.DatasetPatch(**STAMP, required_filters=["id"]))).id == DS
    with pytest.raises(SourceConflict, match="version_conflict"):
        await m.patch(P, DS, cm.DatasetPatch(if_updated_at=NOW, policy_version=2, label="x"))
    for k, v in (("upstream_deleted", True), ("schema_drift", {"reason": "schema_changed"})):
        original = tx.row[k]
        tx.row[k] = v
        with pytest.raises(SourceConflict, match="source_state_invalid"):
            await m.patch(P, DS, valid)
        tx.row[k] = original
    for version in (7,):
        with pytest.raises(SourceConflict, match="source_state_invalid"):
            await m._binding(actual, P, D, tx.row, version)
    original = tx.row["physical"]
    tx.row["physical"] = json.dumps({"file_version_id": str(FILE), "path": "fake"})
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await m._binding(actual, P, D, tx.row, None)
    tx.row["physical"] = original
    tx.file.chmod(0o600)
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await m._binding(actual, P, D, tx.row, None)
    tx.file.chmod(0o400)
    tx.file_row = None
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await m._binding(actual, P, D, tx.row, None)
    direct = tx.row | {
        "kind": "federated",
        "storage": None,
        "origin": "table",
        "source_id": SOURCE,
        "physical": json.dumps(
            {
                "schema": "public",
                "table": "fixture",
                "config_version": 1,
                "discovery_id": str(FILE),
                "native_identity": NATIVE,
            }
        ),
    }
    await m._binding(actual, P, DIRECT, direct, 1)
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await m._binding(actual, P, DIRECT, direct | {"physical": "{}"}, 1)
    tx.direct_row = None
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await m._binding(actual, P, DIRECT, direct, 1)
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await m._binding(actual, P, DIRECT, direct, None)

    async def snapshot(*args: Any) -> Snapshot:
        return MEMBER

    monkeypatch.setattr(cm, "load_snapshot_tx", snapshot)
    with pytest.raises(SourceConflict, match="dataset_not_found"):
        await m.patch(P, DS, valid)
    tx.features = False
    with pytest.raises(SourceConflict, match="permission_denied"):
        await m.patch(P, DS, valid)

    async def stale(*args: Any) -> Snapshot:
        raise PolicyError("fixture")

    monkeypatch.setattr(cm, "load_snapshot_tx", stale)
    with pytest.raises(SourceConflict, match="permission_denied"):
        await m.patch(P, DS, valid)


@pytest.mark.asyncio
async def test_registered_columns_and_hard_secret(
    fixture: tuple[cm.CatalogMutation, Recording],
) -> None:
    m, tx = fixture
    body = cm.RegisteredColumnsBody(
        **STAMP, columns=[cm.ColumnChange(name="id", sensitivity="masked")]
    )
    assert (await m.update_columns(P, DS, body)).policy_version == 3
    tx.columns[0]["sensitivity"] = "secret"
    tx.columns[0]["suspected_credential"] = True
    with pytest.raises(SourceConflict, match="grant_exceeds_own"):
        await m.update_columns(
            P,
            DS,
            cm.RegisteredColumnsBody(
                **STAMP, columns=[cm.ColumnChange(name="id", sensitivity="internal")]
            ),
        )
    tx.columns[0]["suspected_credential"] = False
    tx.columns[0]["semantic_type"] = "bank"
    with pytest.raises(SourceConflict, match="validation_failed"):
        await m.update_columns(
            P,
            DS,
            cm.RegisteredColumnsBody(
                **STAMP,
                columns=[cm.ColumnChange(name="id", semantic_type="text", sensitivity="internal")],
            ),
        )
    tx.columns[0]["semantic_type"] = None
    grant = Grant(
        TENANT,
        UUID(int=50),
        "member",
        str(USER),
        "dataset",
        str(DS),
        frozenset({"discover", "query", "manage"}),
        {"col": str(ID), "op": "eq", "value": 1},
        column_default="visible",
    )
    snap = Snapshot(MEMBER.principal, (grant,), (D,))
    decision = decide(snap.principal, D, "manage", snap.grants, NOW)
    with pytest.raises(SourceConflict, match="grant_exceeds_own"):
        await cm.apply_columns(
            cast(Tx, tx),
            P,
            DS,
            snap,
            D,
            decision,
            frozenset({"df.policy.manage"}),
            [cm.ColumnChange(name="id", sensitivity="internal")],
            None,
            require_full_rows=True,
        )
