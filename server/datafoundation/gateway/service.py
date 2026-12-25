"""Authenticated query orchestration and fail-closed access audit."""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID, uuid4

from sqlglot import exp

from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.config import Settings
from datafoundation.connect.postgres_attach import (
    AttachUnavailable,
    PreparedPostgres,
    verify_prepared_tx,
)
from datafoundation.connect.source_slots import SourceBusy
from datafoundation.engine.async_query import AsyncSnapshotEngine, QueryContext
from datafoundation.engine.cache import EngineBusy
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.query import (
    QueryCanceled,
    QueryInternalError,
    QueryInvalid,
    QueryResourceExceeded,
    QueryRows,
    QueryRuntimeError,
    QueryTimeout,
    SourceUnreachable,
)
from datafoundation.engine.query_io import TemporaryVisible
from datafoundation.policy.decision import PolicyError, VisibleSet
from datafoundation.policy.explain import VisibilityProvider, decide_with_visibility
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Tx
from datafoundation.tenancy.principal import Principal

from .access import AccessRecord, append_access, sql_hash
from .admission import QueryReplayWindow
from .agent import AgentCaller, active_agent
from .file_publisher import FileCatalogPublisher
from .pg_execution import run_postgres, single_postgres
from .query_details import _details as _details
from .registry import MountedCatalog, TrustedCatalogRegistry
from .results import expand_results, register_result, result_snapshots_changed
from .rewrite import CatalogEntry, GatewayError, Rewritten, referenced_datasets, rewrite
from .syntax import _parse_single

_LIMITS = {
    "web": (10_000, 30, 32 * 1024 * 1024),
    "sql": (10_000, 30, 32 * 1024 * 1024),
    "dashboard": (10_000, 30, 32 * 1024 * 1024),
    "agent": (200, 10, 256 * 1024),
}
_ORIGINS = {"sql": "console", "web": "preview", "dashboard": "dashboard", "agent": "agent_tool"}


@dataclass(frozen=True)
class QueryLimits:
    max_rows: int | None = None
    timeout_seconds: int | None = None


@dataclass(frozen=True)
class QueryResult:
    query_id: UUID
    columns: tuple[dict[str, Any], ...]
    rows: tuple[tuple[Any, ...], ...] = field(repr=False)
    row_count: int
    truncated: bool
    truncated_by: str | None
    elapsed_ms: int
    applied: dict[str, Any]
    result_code: str | None = None
    dataset_ids: tuple[UUID, ...] = ()
    source_changed: bool = False


@dataclass
class _Active:
    user: UUID
    session: UUID | None
    canceled: bool = False
    native_started: bool = False
    engine: AsyncSnapshotEngine | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)


def _normalized_limits(
    channel: str, requested: QueryLimits, settings: object
) -> tuple[int, int, int]:
    rows, timeout, size = _LIMITS[channel]
    if isinstance(settings, dict):
        actual = settings.get(channel, {})
        if isinstance(actual, dict):
            for name, bound in (
                ("max_rows", rows),
                ("timeout_seconds", timeout),
                ("max_bytes", size),
            ):
                value = actual.get(name, bound)
                if (
                    type(value) is not int
                    or not (2 if name == "max_bytes" else 1) <= value <= bound
                ):
                    raise GatewayError("policy_error", "tenant query bounds invalid")
                if name == "max_rows":
                    rows = value
                elif name == "timeout_seconds":
                    timeout = value
                else:
                    size = value
    for value, bound in ((requested.max_rows, rows), (requested.timeout_seconds, timeout)):
        if value is not None and (type(value) is not int or not 1 <= value <= bound):
            raise GatewayError("policy_error", "requested query limit exceeds policy")
    return requested.max_rows or rows, requested.timeout_seconds or timeout, size


def _preview_sql(sql: str) -> None:
    """The no-sql-feature route is a simple catalog sample, not a free SQL bypass."""
    root = _parse_single(sql)
    if not isinstance(root, exp.Select):
        raise GatewayError("permission_denied", "preview supports a single dataset")
    allowed = {"expressions", "from_", "limit"}
    if any(value for key, value in root.args.items() if key not in allowed):
        raise GatewayError("permission_denied", "preview supports a simple projection")
    tables = list(root.find_all(exp.Table))
    if (
        len(tables) != 1
        or not isinstance(tables[0].this, exp.Identifier)
        or not tables[0].db
        or tables[0].catalog
    ):
        raise GatewayError("permission_denied", "preview supports a single dataset")
    if not all(isinstance(value, (exp.Column, exp.Star)) for value in root.expressions):
        raise GatewayError("permission_denied", "preview supports simple columns")


async def _active_session(
    tx: Tx, p: Principal, channel: str, *, lock_session: bool = False
) -> None:
    if lock_session:
        await tx.fetchval(
            "SELECT id FROM df.web_sessions WHERE tenant_id=$1 AND id=$2 FOR SHARE",
            p.tenant_id,
            p.session_id,
        )
    row = await tx.fetchrow(
        """SELECT t.status,m.identity FROM df.tenants t JOIN df.org_members m ON m.tenant_id=t.id
        JOIN df.web_sessions s ON s.tenant_id=t.id AND s.user_id=m.id
        WHERE t.id=$1 AND m.id=$2 AND s.id=$3 AND m.status='active' AND s.ended_at IS NULL
        AND s.idle_expires_at>clock_timestamp() AND s.absolute_expires_at>clock_timestamp()""",
        p.tenant_id,
        p.user_id,
        p.session_id,
    )
    if row is None:
        raise GatewayError("unauthorized", "session unavailable")
    if row["status"] != "active" or p.tenant_suspended:
        raise GatewayError("tenant_suspended", "tenant suspended")
    if channel == "sql":
        allowed = await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.org_members m WHERE m.id=$1 AND
            (m.identity='owner' OR EXISTS(SELECT 1 FROM df.feature_grants f
              WHERE 'df.sql.use'=ANY(f.features) AND (f.role_key=m.identity OR
              f.role_key IN(SELECT role_key FROM df.org_member_roles WHERE user_id=m.id)))))""",
            p.user_id,
        )
        if not p.has("df.sql.use") or not allowed:
            raise GatewayError("permission_denied", "missing feature")


async def _current_catalog(
    tx: Tx, snapshot: Snapshot, mounted: MountedCatalog, *, allow_postgres: bool = False
) -> dict[str, CatalogEntry]:
    rows = await tx.fetch(
        """SELECT d.id,d.updated_at,d.required_filters,d.row_estimate,d.api_has_required_params,
        s.config_version AS source_version,s.lifecycle AS source_status
        FROM df.datasets d LEFT JOIN df.sources s ON s.tenant_id=d.tenant_id
          AND s.id=d.source_id LIMIT 10001""",
    )
    if len(rows) > 10000:
        raise GatewayError("policy_error", "catalog size limit")
    by_id = {row["id"]: row for row in rows}
    catalog = {}
    for ds in snapshot.datasets:
        key = f"{ds.space}.{ds.name}"
        entry = mounted.entries.get(key)
        row = by_id.get(ds.id)
        if (
            entry is None
            or (entry.postgres is not None and not allow_postgres)
            or row is None
            or entry.entry.dataset.id != ds.id
            or entry.dataset_updated_at != row["updated_at"]
            or entry.source_version != row["source_version"]
            or (row["source_status"] is not None and row["source_status"] != "enabled")
        ):
            continue
        catalog[key] = CatalogEntry(
            ds,
            entry.entry.physical,
            tuple(row["required_filters"]),
            bool(row["api_has_required_params"]),
            row["row_estimate"],
        )
    return catalog


def _error_code(exc: Exception) -> str:
    if isinstance(exc, GatewayError):
        return exc.code
    if isinstance(exc, EngineBusy):
        return "engine_busy"
    if isinstance(exc, SourceBusy):
        return "source_busy"
    if isinstance(exc, QueryCanceled):
        return "query_canceled"
    if isinstance(exc, QueryTimeout):
        return "query_timeout"
    if isinstance(exc, QueryResourceExceeded):
        return "query_resource_exceeded"
    if isinstance(exc, QueryInvalid):
        return "query_invalid"
    if isinstance(exc, QueryRuntimeError):
        return "query_runtime_error"
    if isinstance(exc, (SourceUnreachable, AttachUnavailable)):
        return "source_unreachable"
    if isinstance(exc, QueryInternalError):
        return "internal_error"
    if isinstance(exc, EngineUnavailable):
        return "engine_unavailable"
    if isinstance(exc, PolicyError):
        return "org_snapshot_stale"
    return "internal_error"


def _status(code: str) -> str:
    if code == "query_timeout":
        return "timeout"
    if code == "query_canceled":
        return "cancelled"
    if code in {
        "permission_denied",
        "dataset_not_found",
        "dataset_query_forbidden",
        "dataset_export_forbidden",
        "tenant_suspended",
        "unauthorized",
        "org_snapshot_stale",
    }:
        return "denied"
    if code in {
        "input_too_large",
        "syntax_error",
        "multiple_statements",
        "statement_not_allowed",
        "syntax_not_allowed",
        "function_not_allowed",
        "too_complex",
        "column_not_found",
        "reserved_name",
        "required_filter_missing",
        "policy_error",
        "query_invalid",
    }:
        return "rejected"
    return "error"


class QueryService:
    """Session-backed web query service, internal caller supplies trusted channel."""

    def __init__(
        self,
        db: Database,
        registry: TrustedCatalogRegistry,
        clock: Clock = SYSTEM_CLOCK,
        publisher: FileCatalogPublisher | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.db, self.registry, self.clock = db, registry, clock
        self.publisher, self.settings = publisher, settings
        self._active: dict[tuple[UUID, UUID], _Active] = {}
        self._replay = QueryReplayWindow()
        self._rates: dict[tuple[UUID, UUID], deque[float]] = {}
        self._lock = asyncio.Lock()

    async def _admit(self, p: Principal | AgentCaller, query: UUID) -> _Active:
        async with self._lock:
            now = time.monotonic()
            member = (p.tenant_id, p.user_id)
            if len(self._rates) >= 10_000 and member not in self._rates:
                for key in list(self._rates):
                    if not self._rates[key] or self._rates[key][-1] < now - 60:
                        self._rates.pop(key)
                if len(self._rates) >= 10_000:
                    raise GatewayError("engine_busy", "query admission full")
            rate = self._rates.setdefault(member, deque())
            while rate and rate[0] <= now - 60:
                rate.popleft()
            if len(rate) >= 60:
                raise GatewayError("too_many_requests", "query rate limit")
            rate.append(now)
            if (
                sum(t == p.tenant_id and a.user == p.user_id for (t, _), a in self._active.items())
                >= 2
            ):
                raise GatewayError("engine_busy", "member query limit")
            key = (p.tenant_id, query)
            if key in self._active:
                raise GatewayError("engine_busy", "query already active")
            if isinstance(p, Principal):
                until = now + max(300.0, (p.session_expires_at - self.clock.now()).total_seconds())
                self._replay.reserve(key, now, until)
            active = _Active(p.user_id, p.session_id if isinstance(p, Principal) else None)
            self._active[key] = active
            return active

    async def cancel(self, p: Principal, query_id: UUID) -> bool:
        # The route has resolved a live session. Recheck before effect, also
        # protecting internal callers from stale/suspended principals.
        try:
            async with self.db.in_tenant(p.tenant_id) as tx:
                await _active_session(tx, p, "web")
        except GatewayError:
            return False
        return await self._cancel(p, query_id)

    async def _cancel(self, p: Principal, query_id: UUID, expected: _Active | None = None) -> bool:
        async with self._lock:
            active = self._active.get((p.tenant_id, query_id))
            if (
                active is None
                or active.user != p.user_id
                or active.session != p.session_id
                or active.canceled
                or (expected is not None and active is not expected)
            ):
                return False
            # Native completion/timeout may already have won. Never acknowledge
            # cancellation if the native controller refused it.
            if active.native_started and not await (
                active.engine or self.registry.runtime.engine
            ).cancel(p.tenant_id, query_id):
                return False
            active.canceled = True
            active.cancel_event.set()
            return True

    async def _watch_disconnect(
        self, p: Principal, qid: UUID, active: _Active, disconnected: asyncio.Event
    ) -> None:
        await disconnected.wait()
        await self._cancel(p, qid, active)

    async def execute(
        self,
        p: Principal,
        sql: str,
        request_id: UUID,
        *,
        channel: str = "sql",
        limits: QueryLimits = QueryLimits(),
        query_id: UUID | None = None,
        turn_id: UUID | None = None,
        visible_sets: Mapping[tuple[str, str], VisibleSet] | None = None,
        disconnected: asyncio.Event | None = None,
    ) -> QueryResult:
        return await self._execute(
            p,
            sql,
            request_id,
            channel=channel,
            limits=limits,
            query_id=query_id,
            turn_id=turn_id,
            visible_sets=visible_sets,
            disconnected=disconnected,
        )

    async def execute_agent(
        self,
        caller: AgentCaller,
        sql: str,
        *,
        limits: QueryLimits = QueryLimits(),
        visible_sets: Mapping[tuple[str, str], VisibleSet] | None = None,
        visibility: VisibilityProvider | None = None,
    ) -> QueryResult:
        """Only a verified signed MCP boundary constructs caller; no web session."""
        if not isinstance(caller, AgentCaller) or caller.tool != "sql_query":
            raise GatewayError("unauthorized", "signed caller unavailable")
        caller.validate()
        return await self._execute(
            caller,
            sql,
            caller.request_id,
            channel="agent",
            limits=limits,
            turn_id=caller.turn_id,
            visible_sets=visible_sets,
            visibility=visibility,
        )

    async def _execute(
        self,
        p: Principal | AgentCaller,
        sql: str,
        request_id: UUID,
        *,
        channel: str = "sql",
        limits: QueryLimits = QueryLimits(),
        query_id: UUID | None = None,
        turn_id: UUID | None = None,
        visible_sets: Mapping[tuple[str, str], VisibleSet] | None = None,
        visibility: VisibilityProvider | None = None,
        disconnected: asyncio.Event | None = None,
    ) -> QueryResult:
        start = time.monotonic()
        qid = query_id or uuid4()
        when = self.clock.now()
        if channel not in _LIMITS:
            raise GatewayError("policy_error", "invalid query channel")
        agent = p if isinstance(p, AgentCaller) else None
        record = AccessRecord(
            p.tenant_id,
            p.user_id,
            p.name if isinstance(p, Principal) else "",
            request_id,
            qid,
            when,
            0,
            sql,
            channel=channel,
            origin=_ORIGINS[channel],
            turn_id=turn_id,
            agent_tool=agent.tool if agent is not None else "",
            zens_request_id=agent.zens_request_id if agent is not None else "",
            agent_key=agent.agent_key if agent is not None else "",
            agent_version=agent.agent_version if agent is not None else None,
            agent_trial=agent.trial if agent is not None else None,
        )
        active = None
        watcher: asyncio.Task[None] | None = None
        plan: Rewritten | None = None
        snapshot = None
        mounted = None
        result = None
        failure = None
        pg_prepared: PreparedPostgres | None = None
        allow_postgres = (
            channel in {"web", "sql"}
            and self.settings is not None
            and self.registry.runtime.federated is not None
        )
        try:
            active = await self._admit(p, qid)
            if isinstance(p, Principal) and disconnected is not None:
                if disconnected.is_set():
                    active.canceled = True
                    active.cancel_event.set()
                watcher = asyncio.create_task(self._watch_disconnect(p, qid, active, disconnected))
            if active.canceled:
                raise QueryCanceled("query canceled")
            async with self.db.in_tenant(p.tenant_id) as tx:
                if isinstance(p, Principal):
                    await _active_session(tx, p, channel)
                snapshot = await load_snapshot_tx(tx, p.tenant_id, p.user_id, channel)
                if agent is not None:
                    record = replace(record, principal_name=await active_agent(tx, agent))
                record = replace(
                    record,
                    authz_version=snapshot.principal.authz_version,
                    policy_version=snapshot.principal.policy_version,
                )
                raw = await tx.fetchval("SELECT query_limits::text FROM df.tenant_settings")
                max_rows, timeout, max_bytes = _normalized_limits(
                    channel, limits, json.loads(raw) if raw else {}
                )
                if channel == "web":
                    _preview_sql(sql)
                    max_rows = min(max_rows, 20)
                if channel == "agent" and len(sql) > 20_000:
                    raise GatewayError("input_too_large", "SQL too long")
                expanded, refs = await expand_results(
                    tx, sql, p.tenant_id, p.user_id, turn_id, channel
                )
                if self.publisher is not None:
                    await self.publisher.refresh(tx, p.tenant_id, snapshot)
                mounted = self.registry.snapshot(p.tenant_id)
                catalog = await _current_catalog(
                    tx, snapshot, mounted, allow_postgres=allow_postgres
                )
                record = replace(record, result_refs=refs)
            if agent is not None and visibility is not None:
                if visible_sets is not None:
                    raise GatewayError("policy_error", "conflicting visibility inputs")
                memo: dict[tuple[str, str], VisibleSet] = {}
                try:
                    async with asyncio.timeout(5):
                        for ds in referenced_datasets(expanded, catalog, p.tenant_id, refs):
                            await decide_with_visibility(
                                snapshot, ds, "query", when, visibility, memo
                            )
                except (PolicyError, TimeoutError) as exc:
                    code = (
                        str(exc)
                        if str(exc) in {"zens_unavailable", "inherit_set_too_large"}
                        else "zens_unavailable"
                        if isinstance(exc, TimeoutError)
                        else "policy_error"
                    )
                    raise GatewayError(code, "visibility unavailable") from None
                # Never bind external keys to a newer authorization snapshot.
                async with self.db.in_tenant(p.tenant_id) as tx:
                    await active_agent(tx, agent)
                    if await load_snapshot_tx(tx, p.tenant_id, p.user_id, channel) != snapshot:
                        raise GatewayError("permission_denied", "authorization changed")
                    if await _current_catalog(tx, snapshot, mounted) != catalog:
                        raise GatewayError("permission_denied", "catalog changed")
                visible_sets = memo
            plan = rewrite(
                expanded,
                catalog,
                snapshot.principal,
                snapshot.grants,
                when,
                max_rows=max_rows,
                visible_sets=visible_sets,
                trusted_result_refs=refs,
            )
            datasets, columns, grants, filters, applied = _details(
                plan, catalog, snapshot, when, visible_sets
            )
            record = replace(
                record,
                rewritten_hash=sql_hash(plan.sql),
                datasets=datasets,
                columns=columns,
                grants=grants,
                row_filters=filters,
            )
            if active.canceled:
                raise QueryCanceled("query canceled")
            remote = single_postgres(mounted, plan)
            if remote is not None:
                runtime, settings = self.registry.runtime.federated, self.settings
                if not allow_postgres or runtime is None or settings is None:
                    raise GatewayError("dataset_not_found", "dataset not found")

                def mark_native(engine: AsyncSnapshotEngine) -> None:
                    if active is None:
                        raise GatewayError("internal_error", "query admission unavailable")
                    active.engine, active.native_started = engine, True

                rows, pg_prepared = await run_postgres(
                    self.db,
                    settings,
                    runtime,
                    remote,
                    QueryContext(p.tenant_id, mounted.generation, qid),
                    plan,
                    canceled=active.cancel_event,
                    on_engine=mark_native,
                    timeout_s=timeout,
                    max_bytes=max_bytes,
                )
            else:
                active.native_started = True
                rows = await self.registry.runtime.engine.query(
                    QueryContext(p.tenant_id, mounted.generation, qid),
                    plan.sql,
                    plan.parameters,
                    max_rows=plan.max_rows,
                    timeout_s=timeout,
                    max_bytes=max_bytes,
                    visible=tuple(
                        TemporaryVisible(rel.name, rel.keys) for rel in plan.visible_relations
                    ),
                    files=tuple(
                        binding
                        for key in plan.datasets
                        if (binding := mounted.entries[key].file) is not None
                    ),
                )
            if active.canceled:
                raise QueryCanceled("query canceled")
            result = self._make_result(qid, rows, applied, start, plan.output_masks)
            record = replace(
                record,
                status="ok",
                rows=len(rows.rows),
                bytes=rows.bytes_returned,
                truncated_by=rows.truncated_by,
            )
        except asyncio.CancelledError:
            failure = GatewayError("query_canceled", "query canceled")
            record = replace(record, status="cancelled", error_code=failure.code)
        except Exception as exc:
            code = "query_canceled" if active is not None and active.canceled else _error_code(exc)
            if active is None:
                # Rejected admissions must not mint another caller's query_id
                # in the audit history (collision/replay/rate rejection).
                record = replace(record, query_id=uuid4())
            failure = GatewayError(code, code)
            record = replace(record, status=_status(code), error_code=code)
        finally:
            if watcher is not None:
                watcher.cancel()
            if active is not None:
                async with self._lock:
                    self._active.pop((p.tenant_id, qid), None)
        record = replace(record, duration_ms=int((time.monotonic() - start) * 1000))
        try:
            async with self.db.in_tenant(p.tenant_id) as tx:
                if (
                    result is not None
                    and plan is not None
                    and snapshot is not None
                    and mounted is not None
                    and failure is None
                ):
                    current = await tx.fetchrow(
                        "SELECT policy_version,org_authz_version,status FROM df.tenants "
                        "WHERE id=$1 FOR SHARE",
                        p.tenant_id,
                    )
                    final_catalog = await _current_catalog(
                        tx, snapshot, mounted, allow_postgres=allow_postgres
                    )
                    try:
                        if isinstance(p, Principal):
                            await _active_session(tx, p, channel, lock_session=True)
                            if pg_prepared is not None:
                                if self.settings is None:
                                    raise GatewayError("engine_unavailable", "source unavailable")
                                await verify_prepared_tx(tx, self.settings, pg_prepared)
                                final_snapshot = await load_snapshot_tx(
                                    tx, p.tenant_id, p.user_id, channel
                                )
                                final_at = self.clock.now()
                                if final_snapshot != snapshot or any(
                                    boundary is not None and when < boundary <= final_at
                                    for grant in snapshot.grants
                                    for boundary in (grant.valid_from, grant.valid_until)
                                ):
                                    raise GatewayError("permission_denied", "authorization changed")
                        elif agent is not None:
                            await active_agent(tx, agent)
                            if visibility is not None:
                                final_snapshot = await load_snapshot_tx(
                                    tx, p.tenant_id, p.user_id, channel
                                )
                                final_at = self.clock.now()
                                if final_snapshot != snapshot or any(
                                    boundary is not None and when < boundary <= final_at
                                    for grant in snapshot.grants
                                    for boundary in (grant.valid_from, grant.valid_until)
                                ):
                                    raise GatewayError("permission_denied", "authorization changed")
                    except (GatewayError, PolicyError, AttachUnavailable) as exc:
                        result = None
                        code = _error_code(exc)
                        failure = GatewayError(code, code)
                    if (
                        current is None
                        or current["status"] != "active"
                        or current["policy_version"] != snapshot.principal.policy_version
                        or current["org_authz_version"] != snapshot.principal.authz_version
                        or not self.registry.current(p.tenant_id, mounted.generation)
                        or not all(key in final_catalog for key in plan.datasets)
                    ):
                        result = None
                        failure = GatewayError("permission_denied", "authorization changed")
                    if failure is not None:
                        record = replace(
                            record,
                            status=_status(failure.code),
                            error_code=failure.code,
                            rows=0,
                            bytes=0,
                            truncated_by=None,
                        )
                    if failure is None and result is not None and agent is not None:
                        result_dataset_ids = tuple(
                            final_catalog[key].dataset.id for key in plan.datasets
                        )
                        versions = {
                            str(final_catalog[key].dataset.id): (
                                str(binding.version)
                                if (binding := mounted.entries[key].file) is not None
                                else None
                            )
                            for key in plan.datasets
                        }
                        try:
                            changed = await result_snapshots_changed(
                                tx,
                                agent.tenant_id,
                                agent.user_id,
                                agent.turn_id,
                                record.result_refs,
                                versions,
                            )
                        except GatewayError as exc:
                            result = None
                            failure = exc
                            record = replace(
                                record,
                                status=_status(exc.code),
                                error_code=exc.code,
                                rows=0,
                                bytes=0,
                                truncated_by=None,
                            )
                        else:
                            result_code = await register_result(
                                tx,
                                agent.tenant_id,
                                agent.user_id,
                                agent.turn_id,
                                sql,
                                result.columns,
                                [
                                    {"dataset_id": dataset, "snapshot_id": version}
                                    for dataset, version in versions.items()
                                ],
                            )
                            result = replace(
                                result,
                                result_code=result_code,
                                dataset_ids=result_dataset_ids,
                                source_changed=changed,
                            )
                await append_access(tx, record)
        except Exception:
            raise GatewayError("audit_unavailable", "audit unavailable") from None
        if failure is not None:
            raise failure
        if result is None:
            raise GatewayError("internal_error", "query result unavailable")
        return result

    @staticmethod
    def _make_result(
        qid: UUID,
        rows: QueryRows,
        applied: dict[str, Any],
        start: float,
        masks: tuple[bool, ...] = (),
    ) -> QueryResult:
        # Until output lineage mapping is complete, mark conservatively when any
        # masked input exists rather than under-reporting derived masked values.
        masked = any(d["masked_columns"] for d in applied["datasets"])
        flags = masks if len(masks) == len(rows.columns) else (masked,) * len(rows.columns)
        columns = tuple(
            {"name": name, "type": type_name, "masked": flag}
            for name, type_name, flag in zip(rows.columns, rows.types, flags, strict=True)
        )
        return QueryResult(
            qid,
            columns,
            rows.rows,
            len(rows.rows),
            rows.truncated,
            rows.truncated_by,
            int((time.monotonic() - start) * 1000),
            applied,
        )
