from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import pytest
from sqlglot import exp

from datafoundation.config import Role, load_settings
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.file_http_source import FileHttpSources
from datafoundation.connect.http.datasets import endpoint_binding
from datafoundation.connect.http.reader import ReadResult
from datafoundation.connect.http.spec import SpecFailure
from datafoundation.connect.http.transport import HttpFailure
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.gateway import api_fetch
from datafoundation.gateway.agent import AgentCaller
from datafoundation.gateway.api_fetch import ApiFetch, _Plan, _project, _type
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.policy.decision import (
    ColumnRule,
    ColumnSpec,
    DatasetSpec,
    Decision,
    Grant,
    PolicyPrincipal,
    VisibleRelation,
)
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database
from tests.support.env import base_env

TENANT, USER, SOURCE, DATASET, COL, SECRET, INSTALL, CLIENT, TURN, REQ = (
    UUID(int=i) for i in range(1, 11)
)
NOW = datetime(2026, 12, 24, tzinfo=UTC)
DATA = DatasetSpec(
    TENANT,
    DATASET,
    "fixture",
    "items",
    "api",
    (
        ColumnSpec(COL, "value", "value", "VARCHAR", "masked", "mask_text"),
        ColumnSpec(SECRET, "secret", "secret", "VARCHAR", "secret"),
    ),
)
DECISION = Decision(True, True, exp.true(), {COL: ColumnRule.MASK, SECRET: ColumnRule.HIDDEN})
ENDPOINT = {
    "key": "read",
    "name": "Read",
    "method": "GET",
    "path": "/read",
    "realtime": {"enabled": True},
    "fields": [
        {"name": "value", "type": "string", "path": "$.value"},
        {"name": "secret", "type": "string", "path": "$.secret"},
    ],
}
SPEC = {
    "spec_version": 1,
    "base_url": "https://example.test",
    "auth": {"type": "none"},
    "test_endpoint": "read",
    "read_endpoints": [ENDPOINT],
}
PLAN = _Plan(
    DATA, DECISION, "Items", SOURCE, 1, 1, SPEC, ENDPOINT, EgressPolicy("single"), 2, "member", 1, 1
)
CALLER = AgentCaller(
    TENANT, USER, INSTALL, CLIENT, TURN, REQ, "api_fetch", frozenset({"openid"}), 1
)
RECORDS = ({"value": "abcdef", "secret": "raw secret"}, {"value": "xyz", "secret": "secret 2"})


@pytest.mark.parametrize(
    "type_name", ["VARCHAR", "integer", "DECIMAL(18, 2)", "DATE", "TIMESTAMPTZ"]
)
def test_type_allowlist(type_name: str) -> None:
    assert _type(type_name) == type_name.upper()


@pytest.mark.parametrize(
    "type_name", ["VARCHAR); DROP TABLE api_rows", "DECIMAL(10,15)", "DECIMAL(100,1)", "BLOB"]
)
def test_type_rejection(type_name: str) -> None:
    with pytest.raises(GatewayError, match="policy_error"):
        _type(type_name)


def test_real_locked_projection_limit_and_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _project(PLAN, RECORDS, 1, False)
    assert result.columns == ("value",) and result.rows == (("a****f",),)
    assert result.truncated and result.truncated_by == "rows"
    assert _project(PLAN, (), 10, False).rows == ()
    assert _project(PLAN, RECORDS, 10, True).truncated_by == "rows"
    monkeypatch.setattr(api_fetch, "_MAX_BYTES", 15)
    assert _project(PLAN, RECORDS, 10, False).truncated_by == "bytes"
    visible = replace(PLAN, decision=replace(DECISION, cols={COL: ColumnRule.VISIBLE}))
    assert _project(
        visible, ({"value": "x'); DROP TABLE api_rows; --", "secret": "hidden"},), 1, False
    ).truncated
    monkeypatch.setattr(api_fetch, "_MAX_BYTES", 1000)
    assert _project(
        visible, ({"value": "x'); DROP TABLE api_rows; --", "secret": "hidden"},), 1, False
    ).rows == (("x'); DROP TABLE api_rows; --",),)


def test_projection_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    for invalid in (
        replace(PLAN, endpoint={}),
        replace(PLAN, dataset=replace(DATA, columns=())),
        replace(PLAN, dataset=replace(DATA, columns=(DATA.columns[0], DATA.columns[0]))),
        replace(
            PLAN, dataset=replace(DATA, columns=(replace(DATA.columns[0], physical="unknown"),))
        ),
        replace(
            PLAN, dataset=replace(DATA, columns=(replace(DATA.columns[0], name="_df_internal"),))
        ),
        replace(PLAN, decision=replace(DECISION, cols={})),
        replace(PLAN, decision=replace(DECISION, relations=(VisibleRelation("x", ()),))),
    ):
        with pytest.raises(GatewayError):
            _project(invalid, RECORDS, 2, False)
    invalid = replace(
        PLAN,
        endpoint={**ENDPOINT, "fields": [{"name": "value", "path": "$.value", "type": "integer"}]},
    )
    with pytest.raises(GatewayError, match="http_upstream_error"):
        _project(invalid, RECORDS, 2, False)

    def bad(*args: Any) -> None:
        raise EngineUnavailable("path")

    monkeypatch.setattr(api_fetch, "open_locked_snapshot", bad)
    with pytest.raises(GatewayError, match="http_upstream_error"):
        _project(PLAN, RECORDS, 2, False)


class Tx:
    def __init__(self) -> None:
        self.row: Any = {
            "label": "Items",
            "physical": json.dumps(endpoint_binding(SPEC, 1, "read")),
            "schema_drift": None,
            "required_filters": [],
            "upstream_deleted": False,
            "id": SOURCE,
            "type": "http_api",
            "lifecycle": "enabled",
            "config": json.dumps(SPEC),
            "config_version": 1,
            "credential_version": 1,
            "max_concurrency": 2,
        }
        self.unsafe: list[dict[str, UUID]] = []
        principal = PolicyPrincipal(
            TENANT, "member", "agent", user_id=USER, authz_version=1, policy_version=1
        )
        grant = Grant(
            TENANT,
            REQ,
            "member",
            str(USER),
            "dataset",
            str(DATASET),
            frozenset({"query", "discover"}),
        )
        self.snapshot = Snapshot(principal, (grant,), (DATA,))
        self.audit: list[Any] = []

    async def fetchval(self, *args: Any) -> datetime:
        return NOW

    async def fetchrow(self, *args: Any) -> Any:
        return self.row

    async def fetch(self, *args: Any) -> Any:
        return self.unsafe


class DB:
    def __init__(self, tx: Tx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == TENANT
        yield self.tx


class FakeReader:
    failure: Exception | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def matches_credentials(self, slots: dict[str, Any]) -> bool:
        return slots == {}

    async def read(self, *args: Any, **kwargs: Any) -> ReadResult:
        if self.failure:
            raise self.failure
        return ReadResult(RECORDS, False, 1)


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> tuple[ApiFetch, Tx]:
    tx = Tx()

    async def snapshot(*args: Any) -> Snapshot:
        return tx.snapshot

    async def active(*args: Any) -> str:
        return "member"

    async def policy(*args: Any) -> EgressPolicy:
        return PLAN.policy

    async def slots(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def audit(_tx: Any, record: Any) -> None:
        tx.audit.append(record)

    monkeypatch.setattr(api_fetch, "load_snapshot_tx", snapshot)
    monkeypatch.setattr(api_fetch, "active_agent", active)
    monkeypatch.setattr(FileHttpSources, "_policy", policy)
    monkeypatch.setattr(api_fetch, "_load_slots", slots)
    monkeypatch.setattr(api_fetch, "Reader", FakeReader)
    monkeypatch.setattr(api_fetch, "append_access", audit)
    return ApiFetch(cast(Database, DB(tx)), load_settings(base_env(), Role.SERVER)), tx


@pytest.mark.asyncio
async def test_actual_plan_validation(service: tuple[ApiFetch, Tx]) -> None:
    svc, tx = service
    result = await svc.fetch(CALLER, DATASET, {})
    assert result.row_count == 2 and tx.audit[-1].status == "ok"
    assert len(svc._readers) == 1
    assert await svc.fetch(CALLER, DATASET, {}) == result
    with pytest.raises(GatewayError, match="dataset_not_found"):
        await svc.fetch(CALLER, SOURCE, {})
    original = tx.snapshot
    tx.snapshot = replace(original, grants=())
    with pytest.raises(GatewayError, match="dataset_not_found"):
        await svc.fetch(CALLER, DATASET, {})
    tx.snapshot = replace(
        original, grants=(replace(original.grants[0], actions=frozenset({"discover"})),)
    )
    with pytest.raises(GatewayError, match="dataset_query_forbidden"):
        await svc.fetch(CALLER, DATASET, {})
    tx.snapshot = replace(original, datasets=(replace(DATA, kind="lake"),))
    with pytest.raises(GatewayError, match="api_dataset_not_queryable"):
        await svc.fetch(CALLER, DATASET, {})
    tx.snapshot = original
    row = tx.row
    without_fields = {
        **SPEC,
        "read_endpoints": [{k: v for k, v in ENDPOINT.items() if k != "fields"}],
    }
    for changed, code in (
        (None, "source_disabled"),
        ({**row, "lifecycle": "disabled"}, "source_disabled"),
        ({**row, "schema_drift": {}}, "dataset_query_forbidden"),
        ({**row, "physical": '{"endpoint":"read"}'}, "dataset_query_forbidden"),
        (
            {**row, "physical": json.dumps(endpoint_binding(SPEC, 1, "missing"))},
            "api_dataset_not_queryable",
        ),
        (
            {
                **row,
                "config": json.dumps(without_fields),
                "physical": json.dumps(endpoint_binding(without_fields, 1, "read")),
            },
            "policy_error",
        ),
    ):
        tx.row = changed
        with pytest.raises(GatewayError, match=code):
            await svc.fetch(CALLER, DATASET, {})
    tx.row = row
    tx.unsafe = [{"id": COL}]
    with pytest.raises(GatewayError, match="dataset_query_forbidden"):
        await svc.fetch(CALLER, DATASET, {})
    tx.unsafe = []
    for exc, code in (
        (HttpFailure("timeout"), "upstream_timeout"),
        (HttpFailure("dns_failed"), "source_unreachable"),
        (HttpFailure("upstream_error"), "http_upstream_error"),
        # Remote HTTP 403 remains an upstream failure, not a local authorization refusal.
        (HttpFailure("permission_denied"), "http_upstream_error"),
        (SpecFailure("/x"), "api_params_invalid"),
        (TimeoutError(), "upstream_timeout"),
        (EngineUnavailable("bad"), "permission_denied"),
    ):
        reader = next(iter(svc._readers.values()))
        cast(Any, reader).failure = exc
        with pytest.raises(GatewayError, match=code):
            await svc.fetch(CALLER, DATASET, {})
        assert tx.audit[-1].error_code == code
    with pytest.raises(GatewayError, match="api_params_invalid"):
        await svc.fetch(replace(CALLER, tool="sql_query"), DATASET, {})
