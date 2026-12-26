"""Recording branch tests complement the real PG retirement gate."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import ValidationError

from datafoundation.connect import catalog_delete as delete
from datafoundation.connect import catalog_dependencies as deps
from datafoundation.connect import catalog_retire_guard as guard
from datafoundation.connect.repository import SourceConflict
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
from datafoundation.store.errors import ForeignKeyViolation
from datafoundation.tenancy.principal import Principal

TENANT, USER, DS, SOURCE, DISC, COL, ACTION, GRANT = (UUID(int=i) for i in range(1, 9))
NOW = datetime(2026, 12, 25, tzinfo=UTC)
P = cast(
    Principal, SimpleNamespace(tenant_id=TENANT, user_id=USER, name="fixture", has=lambda _: True)
)
D = DatasetSpec(
    TENANT, DS, "src", "orders", "federated", (ColumnSpec(COL, "id", "id", "INTEGER", "internal"),)
)
OWNER = Snapshot(
    PolicyPrincipal(TENANT, "member", "web", user_id=USER, account_role="owner", policy_version=3),
    (),
    (D,),
)
MEMBER = Snapshot(replace(OWNER.principal, account_role="member"), (), (D,))
RETIRED = replace(D, columns=(replace(D.columns[0], removed=True),))
OLD_OWNER = replace(OWNER, datasets=(RETIRED,))
NATIVE = {
    "driver": "postgresql",
    "system_identifier": "123",
    "database_oid": 1,
    "relation_oid": 2,
    "config_version": 1,
}
PHYSICAL = {
    "schema": "public",
    "table": "orders",
    "config_version": 1,
    "discovery_id": str(DISC),
    "native_identity": NATIVE,
}
STAMP = delete.DatasetDeleteBody(confirm=True, if_updated_at=NOW, policy_version=3)


class Recording:
    def __init__(self) -> None:
        self.row: dict[str, Any] | None = {
            "id": DS,
            "source_id": SOURCE,
            "kind": "federated",
            "origin": "table",
            "storage": None,
            "physical": json.dumps(PHYSICAL),
            "space": "src",
            "name": "orders",
            "updated_at": NOW,
        }
        self.active_cols = False
        self.source = {"type": "postgresql", "config_version": 1}
        self.latest = {"id": DISC, "status": "succeeded", "truncated": False, "config_version": 1}
        self.obj: dict[str, Any] | None = {
            "native_identity": json.dumps(NATIVE),
            "object_kind": "table",
            "hidden": False,
        }
        self.fk_ok = True
        self.refs: list[dict[str, Any]] = []
        self.sqls: list[dict[str, Any]] = []
        self.columns = [{"id": COL}]
        self.json_ref = False
        self.embedding_table = False
        self.embedding_ref = False
        self.writes: list[str] = []
        self.removed: UUID | None = DS
        self.fk_error = False

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "FROM df.sources" in sql:
            return self.source
        if "FROM df.source_discoveries" in sql:
            return self.latest
        if "FROM df.source_objects" in sql:
            return self.obj
        assert "FROM df.datasets" in sql and "FOR UPDATE" in sql
        return self.row

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "FROM pg_constraint" in sql:
            return (
                [
                    {"nspname": n, "relname": r, "cols": c, "mode": m, "targets_dataset": d}
                    for n, r, c, m, d in deps._EXPECTED_FKS
                ]
                if self.fk_ok
                else []
            )
        if sql == deps._DIRECT:
            assert args[:3] == (TENANT, DS, SOURCE)
            return self.refs
        if sql == deps._SQL:
            return self.sqls
        assert "FROM df.dataset_columns" in sql
        return self.columns

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if sql == deps._JSON:
            assert args[0] == TENANT and args[1] == DS
            return self.json_ref
        if "to_regclass('df.ai_embeddings')" in sql:
            return self.embedding_table
        if "FROM df.ai_embeddings" in sql:
            return self.embedding_ref
        if "SELECT EXISTS(SELECT 1 FROM df.dataset_columns" in sql:
            return self.active_cols
        if "clock_timestamp" in sql:
            return NOW
        if "DELETE FROM df.datasets" in sql:
            self.writes.append(sql)
            if self.fk_error:
                raise ForeignKeyViolation("fixture")
            return self.removed
        assert "FROM df.tenants" in sql and "FOR UPDATE" in sql
        return TENANT

    async def execute(self, sql: str, *args: Any) -> str:
        self.writes.append(sql)
        return "OK"


class RecordingDB:
    def __init__(self, recording: Recording) -> None:
        self.recording = recording

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Recording]:
        assert tenant == TENANT
        yield self.recording


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT id FROM src.orders", True),
        ('SELECT id FROM "src"."orders"', True),
        ("WITH orders AS (SELECT 1 AS id) SELECT id FROM orders", False),
        ("SELECT id FROM src.other", False),
        ("SELECT id FROM orders", None),
        ("SELECT id FROM a.src.orders", None),
        ("SELECT 1; DELETE FROM src.orders", None),
        (None, None),
    ],
)
def test_logical_reference_is_parser_based(sql: object, expected: bool | None) -> None:
    assert deps.logical_reference(sql, "src.orders") is expected


@pytest.mark.asyncio
async def test_retire_only_owner_never_gains_data_permissions() -> None:
    r = Recording()
    tx = cast(Tx, r)
    assert r.row is not None

    async def allowed(snap: Snapshot = OLD_OWNER, *, feature: bool = True) -> bool:
        ds = snap.datasets[0]
        discover = decide(snap.principal, ds, "discover", snap.grants, NOW)
        manage = decide(snap.principal, ds, "manage", snap.grants, NOW)
        assert r.row is not None
        return await guard.can_retire(tx, snap, r.row, discover, manage, feature_granted=feature)

    assert await allowed(OWNER)
    assert not await allowed(OWNER, feature=False)
    assert not await allowed()
    admin = replace(OLD_OWNER, principal=replace(OLD_OWNER.principal, account_role="admin"))
    admin = replace(
        admin,
        grants=(
            Grant(
                TENANT,
                GRANT,
                "member",
                str(USER),
                "dataset",
                str(DS),
                frozenset({"manage"}),
                column_default="visible",
            ),
        ),
    )
    assert not await allowed(admin)
    r.obj = None
    assert await allowed()
    r.active_cols = True
    assert not await allowed()
    r.active_cols = False
    r.latest["truncated"] = True
    assert not await allowed()
    r.latest["truncated"] = False
    r.source["config_version"] = 2
    assert await allowed()
    r.source["type"] = "mysql"
    assert not await allowed()
    r.row["kind"] = "lake"
    assert not await allowed(OWNER)


@pytest.mark.asyncio
async def test_conservative_dependency_checks_and_discovery_crop() -> None:
    r = Recording()
    tx = cast(Tx, r)
    assert r.row is not None

    async def check() -> list[deps.Dependency]:
        assert r.row is not None
        return await deps.dependencies(tx, TENANT, r.row)

    assert await check() == []
    r.fk_ok = False
    assert await check() == [deps._UNKNOWN]
    r.fk_ok = True
    r.refs = [{"kind": "action", "id": str(ACTION), "name": "private action"}]
    assert await check() == [deps.Dependency("action", str(ACTION), "private action")]
    actual = await check()
    hidden = await deps.visible_dependencies(tx, MEMBER, actual)
    assert hidden == [{"kind": "dependency", "id": None, "name": None, "effect": "blocked"}]
    assert (await deps.visible_dependencies(tx, OWNER, actual))[0]["id"] == str(ACTION)
    r.refs = []
    r.sqls = [
        {"kind": "export", "id": str(ACTION), "name": None, "sql": "SELECT id FROM src.other"}
    ]
    assert await check() == []
    r.sqls[0]["sql"] = "SELECT id FROM src.orders"
    assert await check() == [deps.Dependency("export", str(ACTION), None)]
    r.sqls[0]["sql"] = "SELECT id FROM orders"
    assert await check() == [deps._UNKNOWN]
    r.sqls = []
    r.json_ref = True
    assert await check() == [deps._UNKNOWN]
    r.json_ref = False
    r.embedding_table = r.embedding_ref = True
    assert await check() == [deps._UNKNOWN]
    r.embedding_ref = False
    assert await check() == []
    r.refs = [{"kind": "dependency", "id": None, "name": None}] * 1001
    assert await check() == [deps._UNKNOWN]
    r.refs = []
    r.sqls = [{"kind": "dependency", "id": None, "name": None, "sql": "SELECT 1"}] * 1001
    assert await check() == [deps._UNKNOWN]
    r.sqls = []
    r.columns = [{"id": COL}] * 10001
    assert await check() == [deps._UNKNOWN]


@pytest.mark.asyncio
async def test_delete_recording_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Recording()
    actor = OWNER
    feature = True
    allow = True
    failure = False
    audit: list[dict[str, Any]] = []

    async def active(*args: Any) -> None:
        if failure:
            raise PolicyError("fixture")

    async def snapshot(*args: Any) -> Snapshot:
        return actor

    async def features(*args: Any) -> frozenset[str]:
        return frozenset({"df.dataset.manage"}) if feature else frozenset()

    async def permitted(*args: Any, **kwargs: Any) -> bool:
        return allow

    async def record(*args: Any, **kwargs: Any) -> None:
        audit.append(kwargs)

    monkeypatch.setattr(delete, "_active", active)
    monkeypatch.setattr(delete, "load_snapshot_tx", snapshot)
    monkeypatch.setattr(delete, "_current_features", features)
    monkeypatch.setattr(delete, "can_retire", permitted)
    monkeypatch.setattr(delete, "record", record)
    svc = delete.CatalogDelete(cast(Database, RecordingDB(r)))
    with pytest.raises(ValidationError):
        delete.DatasetDeleteBody.model_validate(
            {"confirm": 1, "if_updated_at": NOW, "policy_version": 3}
        )
    with pytest.raises(ValidationError):
        delete.DatasetDeleteBody.model_validate(
            {"confirm": True, "if_updated_at": "2026-12-25", "policy_version": 3}
        )
    with pytest.raises(SourceConflict, match="validation_failed"):
        await svc.delete(P, DS, STAMP.model_copy(update={"confirm": False}))
    feature = False
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.delete(P, DS, STAMP)
    feature = True
    with pytest.raises(SourceConflict, match="dataset_not_found"):
        await svc.delete(P, UUID(int=999), STAMP)
    actor = MEMBER
    with pytest.raises(SourceConflict, match="dataset_not_found"):
        await svc.delete(P, DS, STAMP)
    actor = OLD_OWNER
    allow = False
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.delete(P, DS, STAMP)
    actor = OWNER
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await svc.delete(P, DS, STAMP)
    allow = True
    assert r.row is not None
    row = r.row
    r.row = None
    with pytest.raises(SourceConflict, match="dataset_not_found"):
        await svc.delete(P, DS, STAMP)
    r.row = row
    with pytest.raises(SourceConflict, match="version_conflict"):
        await svc.delete(P, DS, STAMP.model_copy(update={"policy_version": 4}))
    r.refs = [{"kind": "action", "id": str(ACTION), "name": "fixture"}]
    with pytest.raises(delete.DatasetInUse) as blocked:
        await svc.delete(P, DS, STAMP)
    assert blocked.value.details[0]["id"] == str(ACTION) and not r.writes
    r.refs = []
    failure = True
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.delete(P, DS, STAMP)
    failure = False
    r.fk_error = True
    with pytest.raises(delete.DatasetInUse):
        await svc.delete(P, DS, STAMP)
    r.fk_error = False
    r.removed = None
    with pytest.raises(SourceConflict, match="dataset_not_found"):
        await svc.delete(P, DS, STAMP)
    r.removed = DS
    await svc.delete(P, DS, STAMP)
    assert audit[0]["action"] == "dataset.delete" and len(audit) == 1
    assert any("DELETE FROM df.grants" in sql for sql in r.writes)
    assert any("policy_version=policy_version+1" in sql for sql in r.writes)
    assert not any(
        "DELETE FROM df.sources" in sql or "DELETE FROM df.access_log" in sql for sql in r.writes
    )
