from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import FastAPI, Request
from pydantic import SecretStr

from datafoundation.config import Role, load_settings
from datafoundation.connect import source_projection as projection
from datafoundation.connect import source_routes as routes
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.http.transport import HttpFailure
from datafoundation.connect.postgres import ProbeResult
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.source_projection import DraftTest, SavedTest, SourceIn
from datafoundation.connect.source_routes import SourceCatalog
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal
from tests.support.env import base_env

TENANT, USER, PG, HTTP, FILE = (UUID(int=i) for i in range(1, 6))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = cast(
    Principal, SimpleNamespace(tenant_id=TENANT, user_id=USER, name="Owner", has=lambda _: True)
)
SETTINGS = load_settings(base_env(), Role.SERVER)
PG_CONFIG = {
    "host": "example.test",
    "database": "customer",
    "username": "reader",
    "sslmode": "require",
}
HTTP_CONFIG: dict[str, Any] = {
    "spec_version": 1,
    "base_url": "https://example.test",
    "auth": {"type": "bearer", "secret": "token"},
    "test_endpoint": "read",
    "read_endpoints": [{"key": "read", "name": "Read", "method": "GET", "path": "/read"}],
}
PG_BODY = SourceIn(
    key="pg_source",
    name="PG",
    type="postgresql",
    config=PG_CONFIG,
    credentials={"password": SecretStr("fixture")},
)
HTTP_BODY = SourceIn(
    key="http_source",
    name="HTTP",
    type="http_api",
    config=HTTP_CONFIG,
    credentials={"token": SecretStr("fixture")},
)
FILE_BODY = SourceIn(key="file_source", name="File", type="file", config={})
OK = ProbeResult(True, "ok", (), "16.2", 1, NOW)


def row(id: UUID, kind: str, config: dict[str, Any], name: str) -> dict[str, Any]:
    return {
        "id": id,
        "key": kind + "_source",
        "name": name,
        "type": kind,
        "description": "desc",
        "config": json.dumps(config),
        "allow_actions": False,
        "max_concurrency": 2,
        "query_timeout_seconds": 30,
        "lifecycle": "enabled" if kind == "http_api" else "draft",
        "connectivity_status": "ok" if kind == "http_api" else "unknown",
        "connectivity_category": "ok" if kind == "http_api" else "",
        "connectivity_checked_at": NOW if kind == "http_api" else None,
        "connectivity_config_version": 1 if kind == "http_api" else None,
        "discovery_status": "stale" if kind == "postgresql" else "never",
        "discovered_at": None,
        "config_version": 1,
        "owner_id": USER,
        "created_by": USER,
        "created_at": NOW,
        "updated_at": NOW,
        "owner_name": "owner",
        "credential_updated_at": NOW if kind != "file" else None,
        "credential_actor": str(USER),
        "last_seq": None,
        "last_truncated": False,
    }


class Tx:
    def __init__(self) -> None:
        self.rows = [
            row(PG, "postgresql", PG_CONFIG, "PG"),
            row(HTTP, "http_api", HTTP_CONFIG, "HTTP"),
            row(FILE, "file", {}, "File"),
        ]
        self.allowed = {PG, HTTP, FILE}
        self.manage_feature = True
        self.current = self.rows[0]
        self.attempts = 0
        self.ready = False
        self.calls: list[Any] = []
        self.refs: list[dict[str, Any]] = []
        self.name_taken = False

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "UNION ALL SELECT 'action'" in sql:
            return self.refs
        return [r for r in self.rows if args[0] is None or r["id"] == args[0]]

    async def execute(self, sql: str, *args: Any) -> None:
        self.calls.append((sql, args))

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "lower(name)" in sql:
            return self.name_taken
        if "df.feature_grants" in sql:
            return self.manage_feature
        if "count(*)" in sql:
            return self.attempts
        if "file_versions" in sql:
            return self.ready
        return NOW


class DB:
    def __init__(self, tx: Tx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == TENANT
        yield self.tx


class Source:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._sources = self

    async def _policy(self, *args: Any) -> EgressPolicy:
        return EgressPolicy("single")

    async def _permission(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def create(self, p: Any, spec: Any, *args: Any) -> SimpleNamespace:
        return SimpleNamespace(id={"postgresql": PG, "http_api": HTTP, "file": FILE}[spec.kind])

    async def test(self, *args: Any) -> ProbeResult:
        return OK

    async def test_http(self, *args: Any) -> ProbeResult:
        return OK

    async def enable(self, *args: Any) -> None:
        pass

    async def _audit(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def update(self, *args: Any, **kwargs: Any) -> None:
        assert kwargs["expected_updated_at"] == NOW

    async def replace_credential(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def update_http_config(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def replace_http_slots(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def disable(self, *args: Any, **kwargs: Any) -> None:
        if args[-1] == "0" * 16:
            raise SourceConflict("impact_changed")

    async def delete(self, *args: Any, **kwargs: Any) -> None:
        if args[-1] == "0" * 16:
            raise SourceConflict("source_in_use")


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch) -> tuple[SourceCatalog, Tx]:
    tx = Tx()

    async def active(*args: Any, **kwargs: Any) -> None:
        pass

    async def snapshot(*args: Any) -> SimpleNamespace:
        return SimpleNamespace(principal=object(), grants=[], datasets=[])

    async def getrow(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return tx.current

    async def probe(*args: Any, **kwargs: Any) -> ProbeResult:
        return OK

    monkeypatch.setattr(routes, "_active", active)
    monkeypatch.setattr(routes, "_feature", active)
    monkeypatch.setattr(routes, "load_snapshot_tx", snapshot)
    monkeypatch.setattr(routes, "decide_resource", lambda _, r, id, *args: UUID(id) in tx.allowed)
    monkeypatch.setattr(routes, "SourceService", Source)
    monkeypatch.setattr(routes, "FileHttpSources", Source)
    monkeypatch.setattr(routes, "_row", getrow)
    monkeypatch.setattr(routes, "record", active)
    monkeypatch.setattr("datafoundation.connect.postgres.probe_postgres", probe)
    return SourceCatalog(cast(Database, DB(tx)), SETTINGS), tx


def test_credential_projection_and_config_sanitizing() -> None:
    item = projection._source(row(PG, "postgresql", PG_CONFIG, "PG"))
    assert item.credentials["password"].set and item.credentials["password"].updated_by == USER
    assert item.connectivity.needs_retest
    cfg = {
        **HTTP_CONFIG,
        "default_query": {"api_key": "literal", "normal": "abc"},
        "read_endpoints": [
            {**HTTP_CONFIG["read_endpoints"][0], "body": {"token": "{{params.x}}", "normal": "abc"}}
        ],
    }
    http = projection._source(row(HTTP, "http_api", cfg, "HTTP"))
    # malformed template or literal credential config cannot be returned raw
    assert "literal" not in item.model_dump_json() + http.model_dump_json()
    safe, changed = projection._sanitize_http(cfg)
    assert changed and safe["default_query"] == {"normal": "abc"}
    assert "token" not in safe["read_endpoints"][0]["body"]
    bad = row(PG, "postgresql", {"password": "DO-NOT-COPY"}, "bad")
    assert projection._source(bad).config == {}
    assert projection._source(row(FILE, "file", {"secret": "bad"}, "F")).config == {}


@pytest.mark.asyncio
async def test_list_permissions_summary_pagination(svc: tuple[SourceCatalog, Tx]) -> None:
    service, tx = svc
    listing = await service.list(P)
    assert listing.total == 3 and listing.items[0].my_actions == ["discover", "manage"]
    tx.manage_feature = False
    assert (await service.detail(P, PG)).my_actions == ["discover"]
    tx.manage_feature = True
    assert (await service.list(P, kind="http_api", limit=1, sort="-updated_at")).items[0].id == HTTP
    assert (await service.list(P, lifecycle="draft", q="PG")).total == 1
    summary = await service.summary(P)
    assert summary.total == 3 and summary.by_lifecycle.enabled == 1 and summary.discovery_stale == 1
    tx.allowed = {HTTP}
    assert (await service.list(P)).total == 1
    with pytest.raises(SourceConflict, match="source_not_found"):
        await service.detail(P, PG)
    created = await service.detail(P, PG, created=True)
    assert created.id == PG and created.my_actions == []
    with pytest.raises(SourceConflict, match="validation_failed"):
        await service.list(P, limit=0)
    tx.rows *= 18
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await service.list(P)


@pytest.mark.asyncio
async def test_actual_route_service_controls(
    svc: tuple[SourceCatalog, Tx], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, tx = svc
    for body, id in ((PG_BODY, PG), (HTTP_BODY, HTTP), (FILE_BODY, FILE)):
        assert (await service.create(P, body)).id == id
        tx.current = next(r for r in tx.rows if r["id"] == id)
        assert (await service.enable(P, id)).id == id
    for bad in (
        PG_BODY.model_copy(update={"type": "mysql"}),
        PG_BODY.model_copy(update={"owner_id": PG}),
        PG_BODY.model_copy(update={"network": {"mode": "proxy"}}),
        PG_BODY.model_copy(update={"credentials": {}}),
        FILE_BODY.model_copy(update={"credentials": {"token": SecretStr("fixture")}}),
        FILE_BODY.model_copy(update={"query_timeout_seconds": 31}),
        HTTP_BODY.model_copy(update={"credentials": {}}),
        HTTP_BODY.model_copy(
            update={"config": {**HTTP_CONFIG, "default_query": {"api_key": "literal"}}}
        ),
        HTTP_BODY.model_copy(update={"credentials": {"token": SecretStr("")}}),
    ):
        with pytest.raises((SourceConflict, ValueError)):
            await service.create(P, bad)
    tx.current = tx.rows[0]
    assert (await service.saved_test(P, PG, {})).ok
    with pytest.raises(SourceConflict):
        await service.saved_test(P, PG, {"x": 1})
    tx.attempts = 6
    with pytest.raises(SourceConflict, match="too_many_requests"):
        await service.saved_test(P, PG, {})
    tx.attempts = 0
    tx.current = tx.rows[1]
    assert (await service.saved_test(P, HTTP, {})).ok
    tx.current = {
        **tx.rows[1],
        "config": json.dumps(
            {
                **HTTP_CONFIG,
                "read_endpoints": [
                    {"key": "read", "name": "Read", "method": "POST", "path": "/read"}
                ],
            }
        ),
    }
    with pytest.raises(SourceConflict, match="source_test_failed"):
        await service.saved_test(P, HTTP, {})
    tx.current = tx.rows[2]
    assert not (await service.saved_test(P, FILE, {})).ok
    tx.ready = True
    tx.current = {**tx.rows[2], "connectivity_status": "ok", "connectivity_config_version": 1}
    assert (await service.saved_test(P, FILE, {})).ok
    with pytest.raises(SourceConflict):
        await service.saved_test(P, FILE, {"x": 1})
    assert (await service.draft_test(P, DraftTest(**PG_BODY.model_dump()))).ok
    assert not (await service.draft_test(P, DraftTest(**FILE_BODY.model_dump()))).ok

    class Reader:
        failure: Exception | None = None

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def read(self, *args: Any, **kwargs: Any) -> None:
            if self.failure:
                raise self.failure

    monkeypatch.setattr(routes, "Reader", Reader)
    assert (await service.draft_test(P, DraftTest(**HTTP_BODY.model_dump()))).ok
    Reader.failure = HttpFailure("auth_failed")
    assert (
        await service.draft_test(P, DraftTest(**HTTP_BODY.model_dump()))
    ).category == "auth_failed"
    Reader.failure = TimeoutError()
    assert (await service.draft_test(P, DraftTest(**HTTP_BODY.model_dump()))).category == "timeout"


@pytest.mark.asyncio
async def test_typed_handler_contracts(
    svc: tuple[SourceCatalog, Tx], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, tx = svc
    app = FastAPI()
    app.include_router(routes.router)
    schema = app.openapi()
    assert len(schema["paths"]) == 8
    assert set(schema["paths"]["/api/v1/sources/{id}"]) == {"get", "patch", "delete"}
    req = Request({"type": "http", "app": app})
    monkeypatch.setattr(routes, "_service", lambda _: service)
    monkeypatch.setattr(routes, "current_principal", lambda _: P)
    assert (await routes.list_sources(req)).total == 3
    assert (await routes.source_summary(req)).total == 3
    assert (await routes.get_source(req, PG)).id == PG
    assert (await routes.create_source(req, PG_BODY)).id == PG
    assert (await routes.test_draft_source(req, DraftTest(**PG_BODY.model_dump()))).ok
    assert (await routes.test_saved_source(req, PG, SavedTest())).ok
    assert (await routes.enable_source(req, PG)).id == PG
    tx.allowed = set()
    from datafoundation.api.errors import ApiError

    with pytest.raises(ApiError, match="source_not_found"):
        await routes.get_source(req, PG)
    with pytest.raises(ApiError, match="validation_failed"):
        await routes.list_sources(req, limit=0)


@pytest.mark.asyncio
async def test_source_management_routes_and_guards(
    svc: tuple[SourceCatalog, Tx], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, tx = svc
    patch = projection.SourcePatch
    confirm = projection.ImpactConfirm
    delete = projection.DeleteConfirm
    for body, code in [
        (patch(config_version=1), "validation_failed"),
        (patch(config_version=1, name=None), "validation_failed"),
        (
            patch(config_version=1, name="x", credentials={"password": SecretStr("q")}),
            "validation_failed",
        ),
        (patch(config_version=2, name="x"), "source_version_conflict"),
        (patch(config_version=1, name=" x"), "validation_failed"),
        (patch(config_version=1, credentials={"password": SecretStr("")}), "credential_missing"),
        (patch(config_version=1, credentials={"wrong": SecretStr("x")}), "credential_missing"),
    ]:
        with pytest.raises(SourceConflict, match=code):
            await service.patch(P, PG, body)
    tx.name_taken = True
    with pytest.raises(SourceConflict, match="source_name_taken"):
        await service.patch(P, PG, patch(config_version=1, name="Already occupied"))
    tx.name_taken = False
    assert (await service.patch(P, PG, patch(config_version=1, name="Valid"))).id == PG
    assert tx.calls
    assert (
        await service.patch(P, PG, patch(config_version=1, config=PG_CONFIG, description="new"))
    ).id == PG
    assert (
        await service.patch(
            P, PG, patch(config_version=1, credentials={"password": SecretStr("new")})
        )
    ).id == PG
    tx.current = tx.rows[1]
    assert (await service.patch(P, HTTP, patch(config_version=1, config=HTTP_CONFIG))).id == HTTP
    assert (
        await service.patch(
            P, HTTP, patch(config_version=1, credentials={"token": SecretStr("new")})
        )
    ).id == HTTP
    with pytest.raises(SourceConflict, match="credential_missing"):
        await service.patch(P, HTTP, patch(config_version=1, credentials={}))
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await service.patch(P, HTTP, patch(config_version=1, allow_actions=True))
    tx.current = tx.rows[2]
    with pytest.raises(SourceConflict, match="source_type_unsupported"):
        await service.patch(
            P, FILE, patch(config_version=1, credentials={"token": SecretStr("abc")})
        )
    tx.current = {**tx.current, "type": "mysql"}
    with pytest.raises(SourceConflict, match="source_type_unsupported"):
        await service.patch(P, FILE, patch(config_version=1, name="x"))
    tx.current = tx.rows[0]
    tx.refs = [
        {"kind": "action", "id": HTTP, "name": "action"},
        {"kind": "dataset", "id": FILE, "name": "secret metadata"},
    ]
    impact = await service.impact(P, PG)
    assert impact.blocked and impact.total == 2 and impact.items[1].name is None
    assert impact.items[0].name == "action"
    assert (await service.disable(P, PG, confirm(impact_digest=impact.impact_digest))).id == PG
    await service.delete(P, PG, delete(impact_digest=impact.impact_digest, cascade_datasets=True))
    app = FastAPI()
    req = Request({"type": "http", "app": app})
    monkeypatch.setattr(routes, "_service", lambda _: service)
    monkeypatch.setattr(routes, "current_principal", lambda _: P)
    assert (await routes.patch_source(req, PG, patch(config_version=1, name="Valid"))).id == PG
    assert (await routes.source_impact(req, PG)).total == 2
    assert (
        await routes.disable_source(req, PG, confirm(impact_digest=impact.impact_digest))
    ).id == PG
    assert (
        await routes.delete_source(
            req, PG, delete(impact_digest=impact.impact_digest, cascade_datasets=True)
        )
    ).status_code == 204
    from datafoundation.api.errors import ApiError

    with pytest.raises(ApiError, match="impact_changed"):
        await routes.disable_source(req, PG, confirm(impact_digest="0" * 16))
    with pytest.raises(ApiError, match="source_in_use"):
        await routes.delete_source(req, PG, delete(impact_digest="0" * 16, cascade_datasets=True))
    with pytest.raises(ApiError, match="source_in_use"):
        await routes.delete_source(
            req,
            PG,
            delete(impact_digest=impact.impact_digest, cascade_datasets=True, delete_data=True),
        )
    with pytest.raises(ApiError, match="validation_failed"):
        await routes.patch_source(req, PG, patch(config_version=1))
    tx.refs *= 2501
    with pytest.raises(ApiError, match="source_in_use"):
        await routes.source_impact(req, PG)
