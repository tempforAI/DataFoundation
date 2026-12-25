from __future__ import annotations

import ipaddress
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import file_http_source as module
from datafoundation.connect.egress import EgressDenied, EgressPolicy, PinnedTarget
from datafoundation.connect.file_http_source import FileHttpSources, SourceDefinition, _load_slots
from datafoundation.connect.http.credentials import seal_slots
from datafoundation.connect.http.datasets import endpoint_binding
from datafoundation.connect.http.transport import HttpFailure
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import SourceService, SourceView
from datafoundation.policy.decision import PolicyError
from datafoundation.store import Database, Tx
from datafoundation.tenancy.principal import Principal
from tests.support.env import base_env
from tests.support.source_epoch import legacy_epoch_rows, synthetic_ring

TENANT, USER, SOURCE, DATASET = (UUID(int=i) for i in range(1, 5))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
PRINCIPAL = Principal(
    TENANT,
    "test",
    "active",
    UUID(int=5),
    USER,
    "Owner",
    "owner@example.test",
    "owner",
    frozenset(),
    frozenset({"df.source.manage"}),
    None,
    NOW,
)
SETTINGS = load_settings(base_env(), Role.SERVER)
CONFIG = {
    "spec_version": 1,
    "base_url": "https://fixture.test",
    "auth": {"type": "bearer", "secret": "token"},
    "test_endpoint": "items",
    "read_endpoints": [
        {
            "key": "items",
            "name": "Items",
            "method": "GET",
            "path": "/items",
            "fields": [
                {"name": "id", "path": "$.id", "type": "integer"},
                {"name": "amount", "path": "$.amount", "type": "decimal", "scale": 2},
            ],
        }
    ],
}


class Memory:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.row: dict[str, Any] = {
            "id": SOURCE,
            "key": "items",
            "name": "Items",
            "type": "http_api",
            "config": json.dumps(CONFIG),
            "allow_actions": False,
            "config_version": 1,
            "credential_version": 1,
            "lifecycle": "draft",
            "connectivity_status": "ok",
            "connectivity_config_version": 1,
            "max_concurrency": 2,
        }
        item = seal_slots(
            synthetic_ring(SETTINGS.master_key), TENANT, SOURCE, 1, {"token": Secret("sample")}
        )
        self.sealed: dict[str, Any] | None = {
            k: getattr(item, k)
            for k in ("kek_id", "wrapped_dek", "dek_nonce", "nonce", "ciphertext")
        }
        self.count = 0
        self.key = False
        self.name = False
        self.attempts = 0
        self.ready = True
        self.dataset: UUID | None = DATASET
        self.existing: UUID | None = None
        self.applied = True
        self.denied = False

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "JOIN df.sealed_secrets" in sql:
            return self.sealed
        if "FROM df.sources" in sql:
            return self.row.copy()
        raise AssertionError(sql)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "FROM df.tenants" in sql:
            return TENANT
        if "count(*) FROM df.sources" in sql:
            return self.count
        if "WHERE key=" in sql:
            return self.key
        if "lower(name)" in sql:
            return self.name
        if "count(*) FROM df.audit_log" in sql:
            return self.attempts
        if "UPDATE df.sources SET connectivity_status" in sql:
            return self.applied
        if "FROM df.file_versions" in sql:
            return self.ready
        if "INSERT INTO df.datasets" in sql:
            return self.dataset
        if "INSERT INTO df.audit_log" in sql:
            return DATASET
        if "SELECT id FROM df.datasets" in sql:
            return self.existing
        raise AssertionError(sql)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        if "FROM df.key_epoch_state" in sql:
            return legacy_epoch_rows(SETTINGS.master_key)
        if "FROM df.datasets" in sql:
            if self.existing is None:
                return []
            spec = json.loads(self.row["config"])
            ep = spec["read_endpoints"][0]["key"]
            return [
                {
                    "id": self.existing,
                    "name": ep,
                    "physical": json.dumps(endpoint_binding(spec, self.row["config_version"], ep)),
                    "upstream_deleted": False,
                    "schema_drift": None,
                }
            ]
        if "FROM df.dataset_columns" in sql:
            return []
        assert "tenant_egress_rules" in sql
        return [{"kind": "allow", "host": "fixture.test", "cidr": None}]

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return "OK"


class MemoryDB:
    def __init__(self, tx: Memory) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Memory]:
        assert tenant == TENANT
        yield self.tx


class Permission:
    def __init__(self, tx: Memory) -> None:
        self.tx = tx

    async def _permission(self, *args: Any, **kwargs: Any) -> None:
        if self.tx.denied:
            raise SourceConflict("permission_denied")

    async def _audit(self, *args: Any, **kwargs: Any) -> None:
        self.tx.calls.append(("audit", args))

    async def _view(self, tx: Tx, principal: Principal, source: UUID) -> SourceView:
        return SourceView(source, "items", "Items", self.tx.row["type"], "draft", 1, True, False)


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch) -> tuple[FileHttpSources, Memory]:
    tx = Memory()
    obj = FileHttpSources(cast(Database, MemoryDB(tx)), SETTINGS)
    obj._sources = cast(SourceService, Permission(tx))

    async def allow(*args: Any) -> None:
        pass

    async def load(*args: Any) -> Any:
        if tx.denied:
            raise PolicyError("fixture")
        return SimpleNamespace()

    async def pin(policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
        if host == "blocked.test":
            raise EgressDenied("egress_blocked", "fixture")
        if host == "offline.test":
            raise EgressDenied("dns_failed", "fixture")
        return PinnedTarget(host, ipaddress.ip_address("8.8.8.8"), port)

    monkeypatch.setattr(module, "_active", allow)
    monkeypatch.setattr(module, "_feature", allow)
    monkeypatch.setattr(module, "load_snapshot_tx", load)
    monkeypatch.setattr(module, "pin_target", pin)
    return obj, tx


@pytest.mark.req("06:C-20")
@pytest.mark.asyncio
async def test_registry_creation_and_credential_errors(svc: tuple[FileHttpSources, Memory]) -> None:
    obj, tx = svc
    with pytest.raises(SourceConflict):
        SourceDefinition("a", "Invalid", "file", {})
    with pytest.raises(SourceConflict):
        SourceDefinition("valid", "Invalid", "file", {"config": 1})
    definition = SourceDefinition("items", "Items", "http_api", CONFIG)
    slots = {"token": Secret("sample")}
    with pytest.raises(SourceConflict, match="credential_missing"):
        await obj.create(PRINCIPAL, definition)
    with pytest.raises(SourceConflict, match="validation_failed"):
        await obj.create(PRINCIPAL, SourceDefinition("files", "Files", "file", {}), slots)
    tx.denied = True
    with pytest.raises(SourceConflict, match="permission_denied"):
        await obj.create(PRINCIPAL, definition, slots)
    tx.denied = False
    with pytest.raises(SourceConflict, match="egress_blocked"):
        await obj.create(
            PRINCIPAL,
            SourceDefinition(
                "blocked", "Blocked", "http_api", {**CONFIG, "base_url": "https://blocked.test"}
            ),
            slots,
        )
    tx.count = 50
    with pytest.raises(SourceConflict, match="permission_denied"):
        await obj.create(PRINCIPAL, definition, slots)
    tx.count = 0
    tx.key = True
    with pytest.raises(SourceConflict, match="source_key_taken"):
        await obj.create(PRINCIPAL, definition, slots)
    tx.key = False
    tx.name = True
    with pytest.raises(SourceConflict, match="source_name_taken"):
        await obj.create(PRINCIPAL, definition, slots)
    tx.name = False
    assert (await obj.create(PRINCIPAL, definition, slots)).id
    assert (await obj.create(PRINCIPAL, SourceDefinition("files", "Files", "file", {}))).id
    await obj.create(
        PRINCIPAL,
        SourceDefinition(
            "offline", "Offline", "http_api", {**CONFIG, "base_url": "https://offline.test"}
        ),
        slots,
    )
    assert await obj.replace_http_slots(PRINCIPAL, SOURCE, 1, slots)
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await obj.replace_http_slots(PRINCIPAL, SOURCE, 2, slots)
    with pytest.raises(SourceConflict, match="credential_missing"):
        await obj.replace_http_slots(PRINCIPAL, SOURCE, 1, {})
    tx.row["config"] = json.dumps({**CONFIG, "auth": {"type": "none"}})
    assert await obj.replace_http_slots(PRINCIPAL, SOURCE, 1, {})
    assert (
        await _load_slots(
            cast(Tx, tx), TENANT, SOURCE, 1, SETTINGS.master_key, json.loads(tx.row["config"])
        )
        == {}
    )
    tx.row["config"] = json.dumps(CONFIG)
    tx.sealed = None
    with pytest.raises(SourceConflict, match="credential_missing"):
        await _load_slots(cast(Tx, tx), TENANT, SOURCE, 1, SETTINGS.master_key, CONFIG)
    sealed = seal_slots(
        synthetic_ring(SETTINGS.master_key), TENANT, SOURCE, 2, {"token": Secret("sample")}
    )
    tx.sealed = {
        k: getattr(sealed, k) for k in ("kek_id", "wrapped_dek", "dek_nonce", "nonce", "ciphertext")
    }
    with pytest.raises(SourceConflict, match="credential_missing"):
        await _load_slots(cast(Tx, tx), TENANT, SOURCE, 1, SETTINGS.master_key, CONFIG)


@pytest.mark.req("06:C-20")
@pytest.mark.asyncio
async def test_probe_and_enable_controls(
    svc: tuple[FileHttpSources, Memory], monkeypatch: pytest.MonkeyPatch
) -> None:
    obj, tx = svc

    class Reader:
        failure: Exception | None = None

        def __init__(self, config: dict[str, Any], *args: Any, **kwargs: Any) -> None:
            assert config["read_endpoints"][0]["max_pages"] == 1

        async def read(self, *args: Any, **kwargs: Any) -> None:
            assert kwargs["max_rows"] == 1
            if self.failure:
                raise self.failure

    monkeypatch.setattr(module, "Reader", Reader)
    assert (await obj.test_http(PRINCIPAL, SOURCE)).ok
    for failure, category in (
        (HttpFailure("auth_failed"), "auth_failed"),
        (HttpFailure("connect_failed"), "connect_refused"),
        (HttpFailure("other"), "protocol_error"),
        (TimeoutError(), "timeout"),
    ):
        Reader.failure = failure
        assert (await obj.test_http(PRINCIPAL, SOURCE)).category == category
    tx.attempts = 6
    with pytest.raises(SourceConflict, match="too_many_requests"):
        await obj.test_http(PRINCIPAL, SOURCE)
    tx.attempts = 0
    tx.applied = False
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await obj.test_http(PRINCIPAL, SOURCE)
    tx.applied = True
    tx.row["type"] = "file"
    with pytest.raises(SourceConflict, match="source_type_unsupported"):
        await obj.test_http(PRINCIPAL, SOURCE)
    tx.ready = False
    with pytest.raises(SourceConflict, match="source_not_verified"):
        await obj.enable(PRINCIPAL, SOURCE)
    tx.ready = True
    assert await obj.enable(PRINCIPAL, SOURCE)
    tx.row["type"] = "http_api"
    assert await obj.enable(PRINCIPAL, SOURCE)
    tx.dataset = None
    with pytest.raises(SourceConflict, match="dataset_name_taken"):
        await obj.enable(PRINCIPAL, SOURCE)
    tx.existing = DATASET
    assert await obj.enable(PRINCIPAL, SOURCE)
    tx.row["type"] = "postgresql"
    with pytest.raises(SourceConflict, match="source_type_unsupported"):
        await obj.enable(PRINCIPAL, SOURCE)
