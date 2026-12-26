"""Unit database-contract tests with a real native locked engine and real rewrite."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.engine.async_query import AsyncSnapshotEngine
from datafoundation.engine.cache import CacheLimits, EngineBusy, InstanceCache
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.query import (
    QueryCanceled,
    QueryInternalError,
    QueryInvalid,
    QueryResourceExceeded,
    QueryRuntimeError,
    QueryTimeout,
    SourceUnreachable,
)
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway import service as module
from datafoundation.gateway.registry import MountedDataset, TrustedCatalogRegistry
from datafoundation.gateway.results import expand_results
from datafoundation.gateway.rewrite import CatalogEntry, GatewayError
from datafoundation.gateway.service import (
    QueryLimits,
    QueryService,
    _error_code,
    _normalized_limits,
)
from datafoundation.policy.decision import (
    ColumnSpec,
    DatasetSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
)
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx
from datafoundation.tenancy.principal import Principal

TENANT, USER, SESSION, DATASET = (UUID(int=i) for i in range(1, 5))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = Principal(
    TENANT,
    "tenant",
    "active",
    SESSION,
    USER,
    "person",
    "unit@example.invalid",
    "member",
    frozenset(),
    frozenset({"df.sql.use"}),
    None,
    NOW,
)
DS = DatasetSpec(
    TENANT,
    DATASET,
    "raw",
    "orders",
    "lake",
    (
        ColumnSpec(UUID(int=10), "id", "id", "INTEGER", "public"),
        ColumnSpec(UUID(int=11), "region", "region", "VARCHAR", "internal"),
    ),
)
GRANT = Grant(
    TENANT,
    UUID(int=20),
    "member",
    str(USER),
    "dataset",
    str(DATASET),
    frozenset({"query"}),
    row_filter={"col": str(DS.columns[1].id), "op": "eq", "value": "east"},
)


class MemoryTx:
    def __init__(self) -> None:
        self.audit: list[tuple[Any, ...]] = []
        self.active = True
        self.feature = True
        self.status = "active"
        self.policy_stale = False
        self.audit_fail = False
        self.changed = False
        self.limit_json = "{}"
        self.refs = {"r1": "SELECT id FROM raw.orders", "r2": "SELECT id FROM result.r1"}
        self.turn = UUID(int=30)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "FROM df.tenants t JOIN" in sql:
            return {"status": self.status, "identity": "member"} if self.active else None
        if "SELECT policy_version,org_authz_version,status" in sql:
            return {
                "policy_version": 2 if self.policy_stale else 1,
                "org_authz_version": 1,
                "status": "active",
            }
        raise AssertionError(sql)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "FROM df.web_sessions" in sql and "FOR SHARE" in sql:
            return P.session_id if self.active else None
        if "df.org_members" in sql:
            return self.feature
        if "query_limits" in sql:
            return self.limit_json
        if "df.agent_results" in sql:
            return self.refs.get(args[3]) if args[:3] == (TENANT, USER, self.turn) else None
        raise AssertionError(sql)

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "FROM df.datasets" in sql:
            return [
                {
                    "id": DATASET,
                    "updated_at": datetime(2027, 1, 1, tzinfo=UTC) if self.changed else NOW,
                    "required_filters": [],
                    "row_estimate": 2,
                    "source_version": None,
                    "source_status": None,
                    "api_has_required_params": False,
                }
            ]
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        assert "INSERT INTO df.access_log" in sql
        if self.audit_fail:
            raise RuntimeError("synthetic private")
        self.audit.append(args)
        return "OK"


class MemoryDB:
    def __init__(self, tx: MemoryTx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[MemoryTx]:
        assert tenant == TENANT
        yield self.tx


@pytest.fixture
def harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[QueryService, MemoryTx, TrustedCatalogRegistry]]:
    ext = tmp_path / "extensions"
    ext.mkdir()
    (tmp_path / "files" / str(TENANT)).mkdir(parents=True)
    cache = InstanceCache(CacheLimits(512))
    engine = AsyncSnapshotEngine(cache)
    runtime = ServerSnapshotRuntime(tmp_path, ext, cache, engine)
    registry = TrustedCatalogRegistry(runtime)
    registry.publish(
        TENANT,
        1,
        {"raw.orders": MountedDataset(CatalogEntry(DS, ("memory", "main", "orders")), NOW)},
    )
    with cache.acquire(TENANT, 1) as lease:
        lease.cursor.execute(
            "CREATE TABLE orders(id INTEGER,region VARCHAR); "
            "INSERT INTO orders VALUES(1,'east'),(2,'west')"
        )
    tx = MemoryTx()

    async def policy(*args: Any) -> Snapshot:
        return Snapshot(
            PolicyPrincipal(TENANT, "member", args[-1], USER, authz_version=1, policy_version=1),
            (GRANT,),
            (DS,),
        )

    monkeypatch.setattr(module, "load_snapshot_tx", policy)
    svc = QueryService(cast(Database, MemoryDB(tx)), registry)
    try:
        yield svc, tx, registry
    finally:
        assert runtime.close()


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:E-01")
async def test_service_actual_query_audit_failclosed_and_session(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
) -> None:
    svc, tx, registry = harness
    result = await svc.execute(P, "SELECT id FROM raw.orders", uuid4())
    assert result.rows == ((1,),) and tx.audit[-1][12] == "ok"
    tx.active = False
    with pytest.raises(GatewayError, match="unauthorized"):
        await svc.execute(P, "SELECT 1", uuid4())
    tx.active = True
    tx.status = "suspended"
    with pytest.raises(GatewayError, match="tenant_suspended"):
        await svc.execute(P, "SELECT 1", uuid4())
    tx.status = "active"
    tx.feature = False
    with pytest.raises(GatewayError, match="permission_denied"):
        await svc.execute(P, "SELECT 1", uuid4())
    tx.feature = True
    tx.changed = True
    with pytest.raises(GatewayError, match="dataset_not_found"):
        await svc.execute(P, "SELECT id FROM raw.orders", uuid4())
    tx.changed = False
    tx.policy_stale = True
    with pytest.raises(GatewayError, match="permission_denied"):
        await svc.execute(P, "SELECT id FROM raw.orders", uuid4())
    tx.policy_stale = False
    tx.audit_fail = True
    with pytest.raises(GatewayError, match="audit_unavailable"):
        await svc.execute(P, "SELECT id FROM raw.orders", uuid4())
    tx.audit_fail = False
    assert registry.current(TENANT, 1)
    assert not registry.current(TENANT, 2)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("08:S-06")
async def test_service_rate_concurrency_cancel_and_timeout(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
) -> None:
    svc, tx, registry = harness
    q1, q2 = uuid4(), uuid4()
    await svc._admit(P, q1)
    await svc._admit(P, q2)
    with pytest.raises(GatewayError, match="engine_busy"):
        await svc.execute(P, "SELECT 1", uuid4())
    assert not await svc.cancel(replace(P, user_id=UUID(int=99)), q1)
    assert await svc.cancel(P, q1)
    assert not await svc.cancel(P, q1)
    svc._active.clear()
    svc._rates[(TENANT, USER)] = deque([time.monotonic()] * 60)
    with pytest.raises(GatewayError, match="too_many_requests"):
        await svc.execute(P, "SELECT 1", uuid4())
    svc._rates.clear()
    with pytest.raises(GatewayError, match="query_timeout"):
        await svc.execute(
            P,
            "SELECT sum(a.n+b.n) FROM range(100000) a(n) CROSS JOIN range(100000) b(n)",
            uuid4(),
            limits=QueryLimits(timeout_seconds=1),
        )
    assert tx.audit[-1][12] == "timeout"
    q = uuid4()
    task = asyncio.create_task(
        svc.execute(
            P,
            "SELECT sum(a.n+b.n) FROM range(100000) a(n) CROSS JOIN range(100000) b(n)",
            uuid4(),
            query_id=q,
        )
    )
    for _ in range(100):
        if registry.runtime.cache.live_leases:
            break
        await asyncio.sleep(0.01)
    assert await svc.cancel(P, q)
    with pytest.raises(GatewayError, match="query_canceled"):
        await task
    assert not svc._active


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:E-01")
async def test_result_refs_cycle_expiry_identity_and_reauthorization(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
) -> None:
    svc, tx, _ = harness
    expanded, refs = await expand_results(
        cast(Tx, tx), "SELECT id FROM result.r2", TENANT, USER, tx.turn, "agent"
    )
    assert refs == ("r1", "r2") and "raw" in expanded
    result = await svc.execute(
        P, "SELECT id FROM result.r2", uuid4(), channel="agent", turn_id=tx.turn
    )
    assert result.rows == ((1,),)
    for tenant, user, turn, channel in (
        (TENANT, USER, uuid4(), "agent"),
        (TENANT, uuid4(), tx.turn, "agent"),
        (uuid4(), USER, tx.turn, "agent"),
        (TENANT, USER, tx.turn, "sql"),
    ):
        with pytest.raises(GatewayError, match="dataset_not_found"):
            await expand_results(
                cast(Tx, tx), "SELECT id FROM result.r1", tenant, user, turn, channel
            )
    tx.refs["r1"] = "SELECT id FROM result.r2"
    with pytest.raises(GatewayError, match="too_complex"):
        await expand_results(
            cast(Tx, tx), "SELECT id FROM result.r1", TENANT, USER, tx.turn, "agent"
        )


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_registry_monotonic_and_limit_validation(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
) -> None:
    _, _, registry = harness
    mounted = registry.snapshot(TENANT)
    registry.publish(TENANT, 1, mounted.entries)
    with pytest.raises(GatewayError):
        registry.publish(TENANT, 0, mounted.entries)
    with pytest.raises(GatewayError):
        registry.publish(uuid4(), 2, mounted.entries)
    with pytest.raises(GatewayError):
        registry.snapshot(uuid4())
    assert _normalized_limits(
        "sql", QueryLimits(3, 2), {"sql": {"max_rows": 4, "timeout_seconds": 3, "max_bytes": 20}}
    ) == (3, 2, 20)
    with pytest.raises(GatewayError):
        _normalized_limits("sql", QueryLimits(5), {"sql": {"max_rows": 4}})
    with pytest.raises(GatewayError):
        _normalized_limits("sql", QueryLimits(), {"sql": {"max_rows": 10001}})


@pytest.mark.parametrize(
    ("exception", "code"),
    [
        (EngineBusy(), "engine_busy"),
        (QueryCanceled(), "query_canceled"),
        (QueryTimeout(), "query_timeout"),
        (QueryResourceExceeded(), "query_resource_exceeded"),
        (QueryInvalid(), "query_invalid"),
        (QueryRuntimeError(), "query_runtime_error"),
        (SourceUnreachable(), "source_unreachable"),
        (QueryInternalError(), "internal_error"),
        (EngineUnavailable(), "engine_unavailable"),
        (PolicyError(), "org_snapshot_stale"),
        (RuntimeError("private"), "internal_error"),
    ],
)
def test_error_classifies_without_native_text(exception: Exception, code: str) -> None:
    assert _error_code(exception) == code


def test_audit_sql_scrubs_credential_shapes_without_hash_substitution() -> None:
    from datafoundation.gateway.access import audit_sql, sql_hash

    sql = "CREATE SECRET s (TYPE postgres, PASSWORD 'private-synthetic', HOST 'postgresql://user:private@db')"
    sanitized = audit_sql(sql)
    assert "private" not in sanitized and "***" in sanitized
    assert sql_hash(sql) != sql_hash(sanitized)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:E-01")
async def test_route_internal_failure_and_success(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
) -> None:
    from fastapi import FastAPI, Request

    from datafoundation.api.errors import ApiError
    from datafoundation.api.queries import QueryInput, cancel_query, execute_query

    svc, _, _ = harness
    app = FastAPI()
    scope = {"type": "http", "app": app, "state": {"principal": P, "request_id": str(uuid4())}}

    async def receive() -> dict[str, Any]:
        await asyncio.Future()
        raise AssertionError("synthetic receive is pending")

    req = Request(scope, receive)
    body = QueryInput(sql="SELECT id FROM raw.orders", context="console")
    with pytest.raises(ApiError, match="engine_unavailable"):
        await execute_query(req, body)
    app.state.query_service = svc
    assert (await execute_query(req, body))["row_count"] == 1
    with pytest.raises(ApiError, match="column_not_found"):
        await execute_query(
            req, QueryInput(sql="SELECT missing FROM raw.orders", context="console")
        )
    with pytest.raises(ApiError, match="query_not_found"):
        await cancel_query(req, uuid4())


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:E-01")
async def test_preview_no_sql_feature_cannot_become_general_sql(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
) -> None:
    svc, tx, _ = harness
    no_sql = replace(P, features=frozenset())
    tx.feature = False
    result = await svc.execute(no_sql, "SELECT id FROM raw.orders", uuid4(), channel="web")
    assert result.rows == ((1,),)
    for sql in (
        "SELECT count(*) FROM raw.orders",
        "SELECT id FROM raw.orders WHERE id=1",
        "SELECT 1",
        "SELECT * FROM range(100000)",
        "WITH x AS(SELECT id FROM raw.orders) SELECT id FROM x",
    ):
        with pytest.raises(GatewayError, match="permission_denied"):
            await svc.execute(no_sql, sql, uuid4(), channel="web")
    with pytest.raises(GatewayError, match="permission_denied"):
        await svc.execute(no_sql, "SELECT id FROM raw.orders", uuid4(), channel="sql")


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:D-27")
@pytest.mark.parametrize(
    ("attr", "expected"), [("active", "unauthorized"), ("feature", "permission_denied")]
)
async def test_session_or_feature_revoked_after_native_execution(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
    monkeypatch: pytest.MonkeyPatch,
    attr: str,
    expected: str,
) -> None:
    service, tx, registry = harness
    original = registry.runtime.engine.query

    async def revoke(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        setattr(tx, attr, False)
        return result

    monkeypatch.setattr(registry.runtime.engine, "query", revoke)
    with pytest.raises(GatewayError, match=expected):
        await service.execute(P, "SELECT id FROM raw.orders", uuid4())
    assert len(tx.audit) == 1
    assert expected in tx.audit[0]
    assert "denied" in tx.audit[0]


@pytest.mark.security
@pytest.mark.req("08:S-06")
def test_query_id_replay_expiry_and_capacity() -> None:
    from datafoundation.gateway.admission import QueryReplayWindow

    window = QueryReplayWindow(capacity=2)
    first, second, third = ((TENANT, uuid4()) for _ in range(3))
    window.reserve(first, 0, 10)
    window.reserve(second, 0, 20)
    with pytest.raises(GatewayError, match="engine_busy"):
        window.reserve(first, 1, 20)
    with pytest.raises(GatewayError, match="engine_busy"):
        window.reserve(third, 1, 30)
    window.reserve(third, 10, 30)
    with pytest.raises(GatewayError, match="engine_busy"):
        window.reserve(second, 10, 30)
    window.reserve(first, 20, 30)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("08:S-06")
async def test_cancel_session_and_native_timeout_linearization(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc, tx, registry = harness
    query = uuid4()
    active = await svc._admit(P, query)
    assert not await svc.cancel(replace(P, session_id=uuid4()), query)
    tx.active = False
    assert not await svc.cancel(P, query)
    tx.active = True
    active.native_started = True

    async def timeout_won(*args: object) -> bool:
        return False

    monkeypatch.setattr(registry.runtime.engine, "cancel", timeout_won)
    assert not await svc.cancel(P, query)
    assert not active.canceled


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("08:S-06")
async def test_disconnect_before_native_admission_is_audited(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
) -> None:
    svc, tx, registry = harness
    disconnected = asyncio.Event()
    disconnected.set()
    query = uuid4()
    with pytest.raises(GatewayError, match="query_canceled"):
        await svc.execute(P, "SELECT 1", uuid4(), query_id=query, disconnected=disconnected)
    assert tx.audit[-1][12] == "cancelled"
    assert registry.runtime.engine.active_queries == 0
    assert not svc._active
    with pytest.raises(GatewayError, match="engine_busy"):
        await svc.execute(P, "SELECT 1", uuid4(), query_id=query)
    assert tx.audit[-1][5] != query
