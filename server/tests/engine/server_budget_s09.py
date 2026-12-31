"""One real native-cache budget-to-HTTP journey, not all G1-08 or physical RSS.

Only the current fictional member/session and its empty metadata projection are
provided in memory. The original session, policy, rewrite, audit and HTTP code
run unchanged. B/C are owned empty native snapshots, not additional HTTP users.
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.api import queries
from datafoundation.api.app import create_app
from datafoundation.api.routes import CookieNames
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, load_settings
from datafoundation.engine.cache import InstanceCache, QueryLease
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway.registry import TrustedCatalogRegistry
from datafoundation.gateway.service import QueryService
from datafoundation.store import Database
from datafoundation.tenancy.principal import session_token_hash
from tests.support.apptest import Client, StaticReadiness
from tests.support.env import base_env

A = UUID("549dcb82-84cc-4d96-a0d6-56e6dd2397a1")
B = UUID("549dcb82-84cc-4d96-a0d6-56e6dd2397b2")
C = UUID("549dcb82-84cc-4d96-a0d6-56e6dd2397c3")
USER = UUID("79c1676f-4461-4279-b407-1d95e4dadb04")
SESSION = UUID("79c1676f-4461-4279-b407-1d95e4dadb05")
COOKIE_VALUE = "c56-fixed-synthetic-session"
CSRF_VALUE = "c56-fixed-synthetic-csrf"
SQL = "SELECT 1"


@dataclass(frozen=True)
class _AuditProof:
    request_id: UUID
    query_id: UUID
    rewritten_hash: str
    status: str
    error: str
    rows: int


class _MemberTx:
    """Only known current-A/session reads and its two own audit projections."""

    def __init__(self, now: datetime, qids: tuple[UUID, UUID]) -> None:
        self.now = now
        self.expires = now + timedelta(hours=1)
        self.qids = qids
        self.audit: list[_AuditProof] = []
        self.resolutions = 0
        self.session_updates = 0
        self.snapshots = 0

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        text = " ".join(sql.split())
        if text.startswith("SELECT s.user_id, s.absolute_expires_at, t.name AS tenant_name"):
            assert args == (SESSION,)
            assert self.expires > SYSTEM_CLOCK.now()
            self.resolutions += 1
            return {
                "user_id": USER,
                "absolute_expires_at": self.expires,
                "tenant_name": "C56 owned fixture",
                "status": "active",
                "trusted_at": self.now,
            }
        if text.startswith("SELECT m.name, m.email, m.status, m.identity, m.department_id"):
            assert args == (USER,)
            return {
                "name": "C56 member",
                "email": "c56-member@example.invalid",
                "status": "active",
                "identity": "member",
                "department_id": None,
                "dept_name": None,
            }
        if text.startswith("SELECT t.status,m.identity FROM df.tenants t JOIN"):
            assert args == (A, USER, SESSION)
            return {"status": "active", "identity": "member"}
        if text.startswith("SELECT policy_version,org_authz_version,status,"):
            assert args == (A, 600)
            self.snapshots += 1
            return {"policy_version": 1, "org_authz_version": 1, "status": "active", "fresh": True}
        if text.startswith("SELECT authz_version,timezone,"):
            assert args == (600,)
            return {"authz_version": 1, "timezone": "UTC", "fresh": True}
        if text == "SELECT identity,status,department_id FROM df.org_members WHERE id=$1":
            assert args == (USER,)
            return {"identity": "member", "status": "active", "department_id": None}
        if text == (
            "SELECT policy_version,org_authz_version,status FROM df.tenants WHERE id=$1 FOR SHARE"
        ):
            assert args == (A,)
            return {"policy_version": 1, "org_authz_version": 1, "status": "active"}
        raise AssertionError("unexpected C56 current-member row read")

    async def fetchval(self, sql: str, *args: Any) -> Any:
        text = " ".join(sql.split())
        if text == "SELECT id FROM df.web_sessions WHERE tenant_id=$1 AND id=$2 FOR SHARE":
            assert args == (A, SESSION)
            return SESSION
        if text.startswith("SELECT EXISTS(SELECT 1 FROM df.org_members m WHERE m.id=$1"):
            assert args == (USER,)
            return True
        if text == "SELECT query_limits::text FROM df.tenant_settings":
            assert args == ()
            return "{}"
        raise AssertionError("unexpected C56 current-member scalar read")

    async def fetch(self, sql: str, *args: Any) -> Any:
        text = " ".join(sql.split())
        if text == "SELECT role_key FROM df.org_member_roles WHERE user_id = $1":
            assert args == (USER,)
            return []
        if text == "SELECT role_key FROM df.org_member_roles WHERE user_id=$1":
            assert args == (USER,)
            return []
        if text == "SELECT role_key, features FROM df.feature_grants":
            assert args == ()
            return [{"role_key": "member", "features": ["df.sql.use"]}]
        if text == "SELECT id,parent_id,code FROM df.org_departments":
            assert args == ()
            return []
        if text.startswith("SELECT a.key,a.value_type,a.multi,a.source,a.dept_map,"):
            assert args == (USER,)
            return []
        if text == "SELECT * FROM df.grants ORDER BY id LIMIT 5001":
            assert args == ()
            return []
        if text.startswith("SELECT id,space,name,kind,origin,last_snapshot_id,"):
            assert args == () and text.endswith("FROM df.datasets ORDER BY id")
            return []
        if text.startswith("SELECT id,dataset_id,name,source_column,engine_type,sensitivity,"):
            assert args == () and text.endswith("FROM df.dataset_columns ORDER BY ordinal,id")
            return []
        if text.startswith("SELECT d.id,d.updated_at,d.required_filters,d.row_estimate,"):
            assert args == () and text.endswith("AND s.id=d.source_id LIMIT 10001")
            return []
        raise AssertionError("unexpected C56 current-member collection read")

    async def execute(self, sql: str, *args: Any) -> str:
        text = " ".join(sql.split())
        if text.startswith("WITH n AS (SELECT clock_timestamp() AS t) UPDATE df.web_sessions"):
            assert args == (SESSION, self.now)
            self.session_updates += 1
            return "UPDATE 1"
        assert text.startswith("INSERT INTO df.access_log ") and len(args) == 33
        assert args[:3] == (A, str(USER), "C56 member")
        request_id, query_id = args[3:5]
        assert isinstance(request_id, UUID) and request_id.version == 4
        assert isinstance(query_id, UUID) and query_id in self.qids
        assert all(proof.query_id != query_id for proof in self.audit)
        assert args[7] == SQL and args[10:12] == ("sql", "console")
        assert args[14:19] == ("[]",) * 5
        assert args[21:25] == (False, None, 1, 1)
        assert args[25:28] == (None, "query", None)
        rewritten_hash = args[9]
        assert isinstance(rewritten_hash, str) and len(rewritten_hash) == 64
        assert all(character in "0123456789abcdef" for character in rewritten_hash)
        assert isinstance(args[12], str) and isinstance(args[13], str)
        assert type(args[19]) is int
        self.audit.append(
            _AuditProof(request_id, query_id, rewritten_hash, args[12], args[13], args[19])
        )
        return "INSERT 0 1"


class _SessionTx:
    async def fetchrow(self, sql: str, *args: Any) -> dict[str, UUID]:
        assert sql == "SELECT tenant_id, session_id FROM df.resolve_session($1)"
        assert args == (session_token_hash(COOKIE_VALUE),)
        return {"tenant_id": A, "session_id": SESSION}


class _MemoryDB:
    def __init__(self, current: _MemberTx) -> None:
        self.current = current

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[_SessionTx]:
        yield _SessionTx()

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[_MemberTx]:
        assert tenant == A
        yield self.current


def _counts(cache: InstanceCache) -> tuple[int, int, int, int]:
    return (
        cache.live_instances,
        cache.live_memory_mib,
        cache.live_leases,
        cache.pending_cursors,
    )


def _directories(root: Path) -> tuple[str, ...]:
    result = []
    for path in root.rglob("*"):
        assert not path.is_symlink() and path.is_dir()
        result.append(path.relative_to(root).as_posix())
    return tuple(sorted(result))


@pytest.mark.req("08:S-09")
def test_server_budget_evicts_idle_and_returns_busy_when_all_slots_are_leased(
    tmp_path: Path,
) -> None:
    parsed = load_settings(
        base_env(
            DF_ENGINE_MEMORY_BUDGET="1024MiB",
            DF_ENGINE_MAX_INSTANCES="4",
            DF_ENGINE_TENANT_CONCURRENCY="3",
        ),
        Role.SERVER,
    )
    assert parsed.data_dir == "/data" and parsed.engine_memory_budget == 1024
    root = tmp_path / "c56-owned"
    root.mkdir()
    for tenant in (A, B, C):
        (root / "files" / str(tenant)).mkdir(parents=True)
    extensions = root / "extensions"
    extensions.mkdir()
    settings = replace(parsed, values=dict(parsed.values) | {"DF_DATA_DIR": str(root)})
    assert {key for key in parsed.values if parsed.values[key] != settings.values[key]} == {
        "DF_DATA_DIR"
    }
    before = _directories(root)
    runtime = ServerSnapshotRuntime.from_settings(settings, extensions)
    cache = runtime.cache
    first_qid, next_qid = uuid4(), uuid4()
    assert first_qid != next_qid
    metadata = _MemberTx(SYSTEM_CLOCK.now(), (first_qid, next_qid))
    database = cast(Database, _MemoryDB(metadata))
    registry = TrustedCatalogRegistry(runtime)
    service = QueryService(database, registry, settings=settings)
    http: Client | None = None
    first_lease: QueryLease | None = None
    held_lease: QueryLease | None = None
    observed: dict[str, int | tuple[int, ...] | list[int]] = {}
    try:
        assert runtime.data_dir == root and runtime.extension_dir == extensions
        assert runtime.api_projection_reserved_mib == 0 and runtime.federated is None
        assert cache.limits.memory_budget_mib == settings.engine_memory_budget == 1024
        assert cache.limits.max_instances == 4 and cache.limits.tenant_concurrency == 3
        assert cache.limits.busy_seconds == 5 and cache.limits.idle_seconds == 600
        assert runtime.engine._pending_limit == 12
        assert registry._max_catalogs == 64 and service._replay._capacity > 2
        observed["initial"] = _counts(cache)
        assert observed["initial"] == (0, 0, 0, 0)
        for tenant in (A, B, C):
            registry.publish(tenant, 1, {})
            assert not registry.snapshot(tenant).entries
        assert len(registry._catalogs) == 3 < registry._max_catalogs
        started = time.monotonic()
        first_lease = cache.acquire(B, 1)
        held_lease = cache.acquire(C, 1)
        idle_entry, held_entry = first_lease._entry, held_lease._entry
        assert idle_entry.spec.memory_mib == held_entry.spec.memory_mib == 512
        assert idle_entry.spec.preload == held_entry.spec.preload == ()
        observed["leased"] = _counts(cache)
        assert observed["leased"] == (2, 1024, 2, 0)
        app = create_app(
            settings,
            database,
            StaticReadiness(),
            routers=[queries.router],
            query_service=service,
        )
        assert app.state.settings is settings and app.state.query_service is service
        assert service.registry.runtime is runtime
        names = cast(CookieNames, app.state.cookie_names)
        cookies = {names.session: COOKIE_VALUE, names.csrf: CSRF_VALUE}
        headers = {"X-CSRF-Token": CSRF_VALUE}
        http = Client(app)
        assert runtime.engine.active_queries == 0 and not service._active

        busy = http.post(
            "/api/v1/queries",
            cookies=cookies,
            headers=headers,
            json={"query_id": str(first_qid), "sql": SQL, "context": "console"},
        )
        assert busy.status_code == 429 and busy.headers["Retry-After"] == "2"
        assert busy.json() == {"error": {"code": "engine_busy", "message": "engine_busy"}}
        busy_request_id = UUID(busy.headers["X-Request-ID"])
        assert busy_request_id.version == 4
        observed["busy"] = _counts(cache)
        assert observed["busy"] == (2, 1024, 2, 0)
        assert runtime.engine.active_queries == 0 and not service._active
        assert len(metadata.audit) == 1
        assert metadata.audit[0].request_id == busy_request_id
        assert metadata.audit[0].query_id == first_qid
        assert (metadata.audit[0].status, metadata.audit[0].error, metadata.audit[0].rows) == (
            "error",
            "engine_busy",
            0,
        )

        first_lease.release()
        first_lease = None
        observed["released_idle"] = _counts(cache)
        assert observed["released_idle"] == (2, 1024, 1, 0)
        with cache._condition:
            assert idle_entry in cache._entries and held_entry in cache._entries
            assert not idle_entry.leases and len(held_entry.leases) == 1
        assert time.monotonic() - started < cache.limits.idle_seconds

        recovered = http.post(
            "/api/v1/queries",
            cookies=cookies,
            headers=headers,
            json={"query_id": str(next_qid), "sql": SQL, "context": "console"},
        )
        assert recovered.status_code == 200
        payload = recovered.json()
        assert payload["query_id"] == str(next_qid)
        assert payload["rows"] == [[1]] and payload["row_count"] == 1
        assert payload["truncated"] is False and payload["truncated_by"] is None
        assert payload["applied"] == {"filtered": False, "summary": "", "datasets": []}
        recovered_request_id = UUID(recovered.headers["X-Request-ID"])
        assert recovered_request_id.version == 4 and recovered_request_id != busy_request_id
        observed["recovered"] = _counts(cache)
        assert observed["recovered"] == (2, 1024, 1, 0)
        with cache._condition:
            idle_evicted = idle_entry not in cache._entries
            assert idle_evicted and held_entry in cache._entries
            assert {entry.spec.tenant_id for entry in cache._entries} == {A, C}
            assert not held_entry.close_failed and not held_entry.closing
        assert held_lease._entry is held_entry and not held_lease.interrupted.is_set()
        held_result = held_lease.cursor.execute(SQL).fetchone()
        assert held_result == (1,)
        assert time.monotonic() - started < cache.limits.idle_seconds
        assert runtime.engine.active_queries == 0 and not service._active
        assert len(service._rates) == 1 and len(service._rates[(A, USER)]) == 2 < 60
        assert service._replay._keys == {(A, first_qid), (A, next_qid)}
        assert metadata.resolutions == metadata.session_updates == metadata.snapshots == 2
        assert len(metadata.audit) == 2
        assert metadata.audit[1].request_id == recovered_request_id
        assert metadata.audit[1].query_id == next_qid
        assert (metadata.audit[1].status, metadata.audit[1].error, metadata.audit[1].rows) == (
            "ok",
            "",
            1,
        )
        assert metadata.audit[0].rewritten_hash == metadata.audit[1].rewritten_hash
        observed.update(
            configured_memory_mib=cache.limits.memory_budget_mib,
            native_instance_memory_mib=held_entry.spec.memory_mib,
            max_instances=cache.limits.max_instances,
            tenant_concurrency=cache.limits.tenant_concurrency,
            http_statuses=[busy.status_code, recovered.status_code],
            http_requests=metadata.resolutions,
            audit_records=len(metadata.audit),
            active_queries_after=runtime.engine.active_queries,
            idle_evicted=int(idle_evicted),
            held_lease_usable=int(held_result == (1,)),
        )
    finally:
        try:
            if first_lease is not None:
                first_lease.release()
            if held_lease is not None:
                held_lease.release()
            if http is not None:
                http.close()
            assert runtime.close()
            observed["closed"] = _counts(cache)
            assert observed["closed"] == (0, 0, 0, 0)
            assert runtime.engine.active_queries == 0
            assert _directories(root) == before and list(extensions.iterdir()) == []
            observed["owned_dirs_unchanged"] = 1
        finally:
            assert root == tmp_path / "c56-owned" and not root.is_symlink()
            shutil.rmtree(root)
            assert not root.exists()
            observed["owned_root_removed"] = 1
    print("C56_BUDGET_COUNTS " + json.dumps(observed, sort_keys=True))
