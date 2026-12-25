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

from datafoundation.actions import definitions
from datafoundation.actions.definitions import Definition, Definitions
from datafoundation.actions.params import ActionFailure
from datafoundation.connect.repository import SourceConflict
from datafoundation.policy.decision import PolicyError
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal

TENANT, USER, SOURCE, ACTION = (UUID(int=i) for i in range(1, 5))
NATIVE = {
    "driver": "postgresql",
    "system_identifier": "123",
    "database_oid": 1,
    "relation_oid": 2,
    "config_version": 1,
}
NOW = datetime(2026, 12, 24, tzinfo=UTC)
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["x"],
    "properties": {"x": {"type": "string", "maxLength": 10}},
}
DEF = Definition(
    "send",
    "Send",
    "Synthetic action",
    SOURCE,
    {"kind": "http", "write_endpoint": "send"},
    SCHEMA,
    "Send {{params.x}}",
)
PRINCIPAL = cast(
    Principal, SimpleNamespace(tenant_id=TENANT, user_id=USER, name="owner", has=lambda _: True)
)
SPEC = {
    "spec_version": 1,
    "base_url": "https://example.test",
    "auth": {"type": "none"},
    "test_endpoint": "read",
    "read_endpoints": [{"key": "read", "name": "Read", "method": "GET", "path": "/read"}],
    "write_endpoints": [
        {
            "key": "send",
            "name": "Send",
            "method": "POST",
            "path": "/send",
            "body": {"x": "{{params.x}}"},
            "idempotency_header": "Idempotency-Key",
        }
    ],
}


@pytest.mark.parametrize(
    "changes",
    [
        {"key": "Wrong"},
        {"name": ""},
        {"description": "short"},
        {"source_id": "bad"},
        {"irreversible": 1},
        {"agent_enabled": 1},
        {"timeout_seconds": 31},
        {"target": {"kind": "other"}},
        {"target": {"kind": "http", "write_endpoint": 1}},
        {"max_affected_rows": 1},
        {"target": {"kind": "sql", "statement": 1}},
        {
            "target": {
                "kind": "sql",
                "statement": "UPDATE public.t SET x=:x",
                "target_table": "public.t",
                "native_identity": NATIVE,
            },
            "max_affected_rows": 1,
        },
        {"confirm_template": ""},
        {"confirm_template": "{{missing}}"},
        {"confirm_template": "{{params.unknown}}"},
        {"idempotency_key_template": "{{affected_rows}}"},
        {"idempotency_key_template": "{{params.unknown}}"},
    ],
)
def test_definition_rejects_unsafe_shape(changes: dict[str, Any]) -> None:
    with pytest.raises(ActionFailure):
        replace(DEF, **changes)


class Tx:
    def __init__(self) -> None:
        self.feature = True
        self.proved = True
        self.allowed = True
        self.source: Any = {
            "id": SOURCE,
            "type": "http_api",
            "config": json.dumps(SPEC),
            "config_version": 1,
            "lifecycle": "enabled",
            "allow_actions": True,
        }
        self.action: Any = {
            **DEF.__dict__,
            "id": ACTION,
            "owner_id": USER,
            "source_key": "s",
            "source_name": "S",
            "source_config_version": 1,
            "source_lifecycle": "enabled",
            "source_allow_actions": True,
            "owner_name": "Owner",
            "created_at": NOW,
            "updated_at": NOW,
            "target": json.dumps(DEF.target),
            "params_schema": json.dumps(DEF.params_schema),
            "enabled": False,
            "version": 1,
            "config_version": 1,
            "lifecycle": "enabled",
            "allow_actions": True,
        }
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.write_id = ACTION
        self.shape: Any = None
        self.columns: list[dict[str, str]] = []
        self.audit: list[str] = []

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "df.feature_grants" in sql:
            return self.feature
        if "df.audit_log" in sql:
            return self.proved
        if "clock_timestamp()" in sql:
            return NOW
        if "INSERT INTO df.actions" in sql or "DELETE FROM df.actions" in sql:
            return self.write_id
        return TENANT

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "FROM df.source_objects" in sql or "JOIN df.source_discoveries" in sql:
            return self.shape
        if "FROM df.sources" in sql:
            return self.source
        if "FROM df.actions" in sql:
            return self.action
        raise AssertionError(sql)

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        if "source_object_columns" in sql:
            return self.columns
        if "FROM df.datasets" in sql:
            return []
        return [self.action] if self.action else []

    async def execute(self, sql: str, *args: Any) -> None:
        self.calls.append((sql, args))


class DB:
    def __init__(self, tx: Tx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == TENANT
        yield self.tx


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> tuple[Definitions, Tx]:
    tx = Tx()

    async def active(*args: Any) -> None:
        pass

    async def snapshot(*args: Any) -> SimpleNamespace:
        return SimpleNamespace(principal=PRINCIPAL, grants=[])

    async def record(*args: Any, **kwargs: Any) -> None:
        tx.audit.append(kwargs["action"])

    monkeypatch.setattr(definitions, "_active", active)
    monkeypatch.setattr(definitions, "load_snapshot_tx", snapshot)
    monkeypatch.setattr(definitions, "record", record)
    monkeypatch.setattr(definitions, "decide_resource", lambda *args: tx.allowed)
    return Definitions(cast(Database, DB(tx))), tx


@pytest.mark.asyncio
async def test_lifecycle_recording_database(service: tuple[Definitions, Tx]) -> None:
    svc, tx = service
    assert await svc.create(PRINCIPAL, DEF) == ACTION
    view = await svc.get(PRINCIPAL, ACTION)
    assert view["source"]["id"] == SOURCE
    assert view["my_actions"] == ["discover", "manage", "write"]
    assert view["enable_ready"] is True
    items, total = await svc.list(PRINCIPAL)
    assert len(items) == total == 1
    await svc.set_enabled(PRINCIPAL, ACTION, True)
    await svc.set_enabled(PRINCIPAL, ACTION, False)
    await svc.update(PRINCIPAL, ACTION, DEF, 1, enabled=True)
    await svc.update(PRINCIPAL, ACTION, replace(DEF, confirm_template="Other"), 1, enabled=False)
    await svc.delete(PRINCIPAL, ACTION)
    assert tx.audit == [
        "action.create",
        "action.enable",
        "action.disable",
        "action.update",
        "action.update",
        "action.delete",
    ]
    tx.proved = False
    with pytest.raises(ActionFailure, match="action_disabled"):
        await svc.set_enabled(PRINCIPAL, ACTION, True)
    with pytest.raises(ActionFailure, match="action_disabled"):
        await svc.update(PRINCIPAL, ACTION, DEF, 1, enabled=True)
    with pytest.raises(ActionFailure, match="action_changed"):
        await svc.update(PRINCIPAL, ACTION, DEF, 2)
    with pytest.raises(ActionFailure, match="action_changed"):
        await svc.update(PRINCIPAL, ACTION, replace(DEF, confirm_template="Other"), 1, enabled=True)
    tx.action = None
    for awaitable in (
        svc.get(PRINCIPAL, ACTION),
        svc.set_enabled(PRINCIPAL, ACTION, True),
        svc.update(PRINCIPAL, ACTION, DEF, 1),
    ):
        with pytest.raises(ActionFailure, match="action_not_found"):
            await awaitable
    tx.write_id = None  # type: ignore[assignment]
    for mutation in (svc.create(PRINCIPAL, DEF), svc.delete(PRINCIPAL, ACTION)):
        with pytest.raises(ActionFailure):
            await mutation


@pytest.mark.asyncio
async def test_permission_source_and_sql_fail_closed(
    service: tuple[Definitions, Tx], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, tx = service
    tx.feature = False
    with pytest.raises(ActionFailure, match="permission_denied"):
        await svc.create(PRINCIPAL, DEF)
    tx.feature = True
    tx.allowed = False
    with pytest.raises(ActionFailure, match="action_not_found"):
        await svc.get(PRINCIPAL, ACTION)
    with pytest.raises(ActionFailure, match="action_not_found"):
        await svc.delete(PRINCIPAL, ACTION)
    with pytest.raises(ActionFailure, match="source_state_invalid"):
        await svc.create(PRINCIPAL, DEF)
    assert (await svc.list(PRINCIPAL))[1] == 0
    with pytest.raises(ActionFailure, match="validation_failed"):
        await svc.list(PRINCIPAL, limit=201)
    tx.allowed = True
    tx.source["lifecycle"] = "disabled"
    with pytest.raises(ActionFailure, match="source_state_invalid"):
        await svc.create(PRINCIPAL, DEF)
    tx.action["lifecycle"] = "disabled"
    with pytest.raises(ActionFailure, match="source_state_invalid"):
        await svc.set_enabled(PRINCIPAL, ACTION, True)
    tx.source["lifecycle"] = "enabled"
    with pytest.raises(ActionFailure, match="action_target_not_found"):
        await svc.create(
            PRINCIPAL, replace(DEF, target={"kind": "http", "write_endpoint": "missing"})
        )
    tx.source["type"] = "postgresql"
    with pytest.raises(ActionFailure, match="source_state_invalid"):
        await svc.create(PRINCIPAL, DEF)
    sql = replace(
        DEF,
        target={
            "kind": "sql",
            "target_table": "public.t",
            "statement": "UPDATE public.t SET x=:x WHERE x=:x",
        },
        max_affected_rows=1,
    )
    with pytest.raises(ActionFailure, match="action_sql_forbidden"):
        await svc.create(PRINCIPAL, sql)
    tx.shape = {
        "id": ACTION,
        "primary_key": ["x"],
        "object_kind": "table",
        "table_engine": None,
        "native_identity": json.dumps(NATIVE),
    }
    tx.columns = [{"name": "x"}]
    # Recording test validates composition; actual SQL grammar and PG run are separate fixtures.
    monkeypatch.setattr(definitions, "parse_action", lambda *args: None)
    assert await svc.create(PRINCIPAL, sql) == ACTION

    async def revoked(*args: Any) -> None:
        raise SourceConflict("session")

    monkeypatch.setattr(definitions, "_active", revoked)
    for awaitable in (svc.get(PRINCIPAL, ACTION), svc.list(PRINCIPAL), svc.create(PRINCIPAL, DEF)):
        with pytest.raises(ActionFailure):
            await awaitable

    async def broken(*args: Any) -> None:
        raise PolicyError("invalid")

    monkeypatch.setattr(definitions, "_active", broken)
    with pytest.raises(ActionFailure):
        await svc.create(PRINCIPAL, DEF)
