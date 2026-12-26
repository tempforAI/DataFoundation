"""Signed-agent realtime API read with post-read gateway policy (11 §4.4).

Only verified MCP ingress constructs AgentCaller. Raw records stay in an
isolated in-memory locked DuckDB instance and are never returned or audited.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import UUID, uuid4

from sqlglot import exp

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Settings
from datafoundation.connect.credentials import CredentialEpoch
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.file_http_source import (
    FileHttpSources,
    _load_slots,
    http_credential_epoch,
)
from datafoundation.connect.http.datasets import endpoint_binding
from datafoundation.connect.http.reader import Reader
from datafoundation.connect.http.shape import project
from datafoundation.connect.http.spec import SpecFailure, validate_spec
from datafoundation.connect.http.transport import HttpFailure
from datafoundation.connect.repository import SourceConflict
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec, open_locked_snapshot
from datafoundation.engine.query_io import TemporaryVisible, install_visible, wire_row
from datafoundation.policy.decision import (
    ColumnRule,
    DatasetSpec,
    Decision,
    PolicyError,
    VisibleSet,
    decide,
)
from datafoundation.policy.explain import VisibilityProvider, decide_with_visibility
from datafoundation.policy.masking import mask_expression
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Tx

from .access import AccessRecord, append_access
from .agent import AgentCaller, active_agent
from .rewrite import GatewayError

_MAX_BYTES = 256 * 1024
# Independent locked server projection consumes one real reserved 512 MiB
# engine budget. All instances and tenants in this process share this slot.
_ADMISSION = threading.Lock()


@asynccontextmanager
async def _slot() -> AsyncIterator[None]:
    while not _ADMISSION.acquire(blocking=False):
        await asyncio.sleep(0.025)
    try:
        yield
    finally:
        _ADMISSION.release()


async def _native_project(
    plan: _Plan, records: tuple[dict[str, Any], ...], max_rows: int, upstream_cut: bool
) -> ApiResult:
    # Cancellation does not stop a native DuckDB thread. Keep the real task
    # alive and hold process admission until its finally closes the engine.
    work = asyncio.create_task(asyncio.to_thread(_project, plan, records, max_rows, upstream_cut))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not work.cancelled():
            work.exception()
        raise


_TYPES = frozenset(
    {
        "VARCHAR",
        "BOOLEAN",
        "BIGINT",
        "INTEGER",
        "DOUBLE",
        "FLOAT",
        "DATE",
        "TIMESTAMP",
        "TIMESTAMP WITH TIME ZONE",
        "TIMESTAMPTZ",
        "JSON",
    }
)
_DECIMAL = re.compile(r"DECIMAL\(([1-9]|[12][0-9]|3[0-8]),\s*(0|[1-9]|[12][0-9]|3[0-8])\)")


@dataclass(frozen=True)
class ApiResult:
    label: str
    columns: tuple[str, ...]
    rows: tuple[tuple[object, ...], ...] = field(repr=False)
    truncated: bool
    row_count: int
    truncated_by: str | None = None


@dataclass(frozen=True)
class _Plan:
    dataset: DatasetSpec
    decision: Decision
    label: str
    source_id: UUID
    config_version: int
    credential_version: int
    config: dict[str, Any] = field(repr=False)
    endpoint: dict[str, Any] = field(repr=False)
    policy: EgressPolicy
    concurrency: int
    name: str
    authz_version: int
    policy_version: int


def _type(raw: str) -> str:
    value = raw.upper()
    match = _DECIMAL.fullmatch(value)
    if value not in _TYPES and (not match or int(match[2]) > int(match[1])):
        raise GatewayError("policy_error", "unsupported API field type")
    return value


def _project(
    plan: _Plan, records: tuple[dict[str, Any], ...], max_rows: int, upstream_cut: bool
) -> ApiResult:
    fields = plan.endpoint.get("fields")
    if not isinstance(fields, list) or not fields:
        raise GatewayError("policy_error", "stable API field registration required")
    projected = project(records, fields)
    if projected.cast_failures or projected.columns_truncated:
        raise GatewayError("http_upstream_error", "API result schema changed")
    available = {c.name for c in projected.columns}
    columns = tuple(c for c in plan.dataset.columns if not c.removed)
    if len(columns) > 500 or not columns or len({c.physical for c in columns}) != len(columns):
        raise GatewayError("policy_error", "API field registration invalid")
    if any(c.physical not in available for c in columns):
        raise GatewayError("http_upstream_error", "API result schema changed")
    exposed = tuple(
        c for c in columns if plan.decision.cols.get(c.id, ColumnRule.HIDDEN) != ColumnRule.HIDDEN
    )
    if not exposed:
        raise GatewayError("dataset_query_forbidden", "API policy unavailable")
    if any(c.name.startswith("_df_") for c in exposed):
        raise GatewayError("policy_error", "system field exposure")
    # SQL is generated only from the trusted catalog identifier AST and fixed
    # type allowlist. Actual upstream values are bound, never parsed as SQL.
    select = []
    for c in exposed:
        expr = (
            mask_expression(c)
            if plan.decision.cols[c.id] == ColumnRule.MASK
            else exp.column(c.physical, table="__src", quoted=True)
        )
        select.append(exp.alias_(expr, c.name, quoted=True))
    query = (
        exp.select(*select)
        .from_(
            exp.Table(
                this=exp.to_identifier("api_rows", quoted=True),
                alias=exp.TableAlias(this=exp.to_identifier("__src", quoted=True)),
            )
        )
        .where(plan.decision.rows.copy())
        .limit(max_rows + 1)
        .sql(dialect="duckdb", identify=True)
    )
    definition = ", ".join(
        exp.to_identifier(c.physical, quoted=True).sql(dialect="duckdb")
        + " "
        + _type(c.engine_type)
        for c in columns
    )
    # This independent engine has no files, secrets, user SQL, external
    # access, or extensions; factory supplies the same strict self checks.
    try:
        with TemporaryDirectory(prefix="df-api-") as tmp:
            root = Path(tmp).resolve()
            (root / "files" / str(plan.dataset.tenant_id)).mkdir(parents=True)
            extension_dir = root / "extensions"
            extension_dir.mkdir()
            con = open_locked_snapshot(SnapshotSpec(root, extension_dir, plan.dataset.tenant_id))
            try:
                con.execute("CREATE TEMP TABLE api_rows (" + definition + ")")  # noqa: S608
                if projected.rows:
                    con.executemany(
                        "INSERT INTO api_rows VALUES (" + ",".join("?" for _ in columns) + ")",  # noqa: S608
                        [tuple(row[c.physical] for c in columns) for row in projected.rows],
                    )
                install_visible(
                    con,
                    tuple(TemporaryVisible(r.name, r.keys) for r in plan.decision.relations),
                    [],
                    lambda: False,
                )
                cursor = con.execute(query)
                result: list[tuple[object, ...]] = []
                total_bytes = len(json.dumps([c.name for c in exposed]).encode()) + 2
                cut = "rows" if upstream_cut else None
                for raw in cursor.fetchall():
                    wire, size = wire_row(raw)
                    if len(result) >= max_rows:
                        cut = "rows"
                        break
                    if total_bytes + size + 1 > _MAX_BYTES:
                        cut = "bytes"
                        break
                    total_bytes += size + 1
                    result.append(wire)
            finally:
                con.close()
    except Exception:
        raise GatewayError(
            "http_upstream_error", "API result could not be safely processed"
        ) from None
    return ApiResult(
        plan.label, tuple(c.name for c in exposed), tuple(result), cut is not None, len(result), cut
    )


class ApiFetch:
    def __init__(
        self, db: Database, settings: Settings, visibility: VisibilityProvider | None = None
    ) -> None:
        self.db, self.settings, self.visibility = db, settings, visibility
        # Cache Reader by tenant, source, config, credential, and current egress
        # policy. Never silently replace a live reader bypassing rate limiting.
        self._readers: dict[tuple[UUID, UUID, int, int, EgressPolicy], Reader] = {}
        self._reader_epochs: dict[
            tuple[UUID, UUID, int, int, EgressPolicy], CredentialEpoch | None
        ] = {}

    async def _plan(
        self,
        tx: Tx,
        caller: AgentCaller,
        dataset: UUID,
        *,
        expected: Snapshot | None = None,
        visible_sets: Mapping[tuple[str, str], VisibleSet] | None = None,
    ) -> _Plan:
        snapshot = await load_snapshot_tx(tx, caller.tenant_id, caller.user_id, "agent")
        name = await active_agent(tx, caller)
        if expected is not None and snapshot != expected:
            raise GatewayError("permission_denied", "API authorization changed")
        now = await tx.fetchval("SELECT clock_timestamp()")
        ds = next((d for d in snapshot.datasets if d.id == dataset), None)
        if ds is None:
            raise GatewayError("dataset_not_found", "dataset unavailable")
        decision = decide(
            snapshot.principal, ds, "query", snapshot.grants, now, visible_sets=visible_sets
        )
        if not decision.discoverable:
            raise GatewayError("dataset_not_found", "dataset unavailable")
        if not decision.allowed:
            raise GatewayError("dataset_query_forbidden", "dataset query unavailable")
        if ds.kind != "api":
            raise GatewayError("api_dataset_not_queryable", "use sql_query")
        row = await tx.fetchrow(
            """SELECT d.label,d.physical::text,d.required_filters,d.upstream_deleted,d.schema_drift,
            s.id,s.type,s.lifecycle,s.config::text,s.config_version,s.credential_version,
            s.max_concurrency FROM df.datasets d JOIN df.sources s ON s.id=d.source_id
            AND s.tenant_id=d.tenant_id WHERE d.id=$1 FOR SHARE OF d,s""",
            dataset,
        )
        if (
            row is None
            or row["upstream_deleted"]
            or row["lifecycle"] != "enabled"
            or row["type"] != "http_api"
        ):
            raise GatewayError("source_disabled", "API source unavailable")
        if row["schema_drift"] is not None or row["required_filters"]:
            raise GatewayError("dataset_query_forbidden", "API dataset policy unavailable")
        spec = json.loads(row["config"])
        validate_spec(spec)
        physical = json.loads(row["physical"])
        endpoint_key = physical.get("endpoint")
        if not isinstance(endpoint_key, str) or physical != endpoint_binding(
            spec, row["config_version"], endpoint_key
        ):
            raise GatewayError("dataset_query_forbidden", "API dataset binding requires review")
        endpoint = next(
            (ep for ep in spec.get("read_endpoints", []) if ep["key"] == endpoint_key), None
        )
        if (
            endpoint is None
            or not endpoint.get("as_dataset", True)
            or not endpoint.get("realtime", {}).get("enabled")
        ):
            raise GatewayError("api_dataset_not_queryable", "API endpoint unavailable")
        if not endpoint.get("fields"):
            raise GatewayError("policy_error", "stable API field registration required")
        # Pending, system and suspected credentials may be present in policy
        # row predicates but may never escape as an agent output field.
        unsafe = await tx.fetch(
            """SELECT id FROM df.dataset_columns WHERE dataset_id=$1 AND
            (is_system OR suspected_credential OR sensitivity_pending OR removed_at IS NOT NULL)""",
            dataset,
        )
        hidden = {r["id"] for r in unsafe} | {
            c.id for c in ds.columns if c.engine_type.upper() == "JSON"
        }
        decision = replace(
            decision,
            cols={
                id: ColumnRule.HIDDEN if id in hidden else rule
                for id, rule in decision.cols.items()
            },
        )
        if not any(rule != ColumnRule.HIDDEN for rule in decision.cols.values()):
            raise GatewayError("dataset_query_forbidden", "API policy unavailable")
        policy = await FileHttpSources(self.db, self.settings)._policy(tx)
        return _Plan(
            ds,
            decision,
            row["label"] or ds.name,
            row["id"],
            row["config_version"],
            row["credential_version"],
            spec,
            endpoint,
            policy,
            row["max_concurrency"],
            name,
            snapshot.principal.authz_version,
            snapshot.principal.policy_version,
        )

    async def fetch(
        self, caller: AgentCaller, dataset: UUID, params: dict[str, Any], max_rows: int = 50
    ) -> ApiResult:
        if (
            caller.tool != "api_fetch"
            or not isinstance(dataset, UUID)
            or type(params) is not dict
            or type(max_rows) is not int
            or not 1 <= max_rows <= 200
        ):
            raise GatewayError("api_params_invalid", "invalid API request")
        started = SYSTEM_CLOCK.now()
        audit = AccessRecord(
            caller.tenant_id,
            caller.user_id,
            "",
            caller.request_id,
            uuid4(),
            started,
            0,
            "",
            channel="agent",
            origin="agent_tool",
            turn_id=caller.turn_id,
            agent_tool=caller.tool,
            zens_request_id=caller.zens_request_id,
            agent_key=caller.agent_key,
            agent_version=caller.agent_version,
            agent_trial=caller.trial,
        )
        try:
            async with asyncio.timeout(8), _slot():
                expected = None
                memo: dict[tuple[str, str], VisibleSet] = {}
                if self.visibility is not None:
                    async with self.db.in_tenant(caller.tenant_id) as tx:
                        await active_agent(tx, caller)
                        expected = await load_snapshot_tx(
                            tx, caller.tenant_id, caller.user_id, "agent"
                        )
                        at = await tx.fetchval("SELECT clock_timestamp()")
                        ds = next((d for d in expected.datasets if d.id == dataset), None)
                        if ds is None:
                            raise GatewayError("dataset_not_found", "dataset unavailable")
                        if ds.kind != "api":
                            raise GatewayError("api_dataset_not_queryable", "use sql_query")
                    try:
                        await decide_with_visibility(
                            expected, ds, "query", at, self.visibility, memo
                        )
                    except PolicyError as exc:
                        code = (
                            str(exc)
                            if str(exc) in {"zens_unavailable", "inherit_set_too_large"}
                            else "dataset_query_forbidden"
                        )
                        raise GatewayError(code, "visibility unavailable") from None
                async with self.db.in_tenant(caller.tenant_id) as tx:
                    original = await self._plan(
                        tx, caller, dataset, expected=expected, visible_sets=memo
                    )
                    schema = original.endpoint.get("params", {}).get("properties", {})
                    clean = {k: v for k, v in params.items() if k in schema}
                    key = (
                        caller.tenant_id,
                        original.source_id,
                        original.config_version,
                        original.credential_version,
                        original.policy,
                    )
                    epoch = await http_credential_epoch(
                        tx,
                        self.settings.master_key,
                        self.settings.master_key_previous,
                        original.config,
                    )
                    slots = (
                        {}
                        if epoch is None
                        else await _load_slots(
                            tx,
                            caller.tenant_id,
                            original.source_id,
                            original.credential_version,
                            self.settings.master_key,
                            original.config,
                            previous=self.settings.master_key_previous,
                        )
                    )
                    if (
                        await http_credential_epoch(
                            tx,
                            self.settings.master_key,
                            self.settings.master_key_previous,
                            original.config,
                        )
                        != epoch
                    ):
                        raise GatewayError("permission_denied", "API credential epoch changed")
                    reader = self._readers.get(key)
                    if reader is None:
                        if len(self._readers) >= 1024:
                            raise GatewayError("source_busy", "API reader capacity reached")
                        reader = Reader(
                            original.config,
                            slots,
                            original.policy,
                            concurrency=original.concurrency,
                        )
                        self._readers[key] = reader
                        self._reader_epochs[key] = epoch
                    elif self._reader_epochs.get(key) != epoch or not reader.matches_credentials(
                        slots
                    ):
                        # Never replace a potentially active reader and reset
                        # its semaphore/token bucket on an epoch change. Old
                        # process/cache is conservatively unavailable until
                        # the coordinated drain; a fresh node can load it.
                        raise GatewayError("permission_denied", "API credential epoch changed")

                async def authorize_reader() -> None:
                    if epoch is None:
                        return
                    try:
                        async with self.db.in_tenant(caller.tenant_id) as scoped:
                            latest = await self._plan(
                                scoped, caller, dataset, expected=expected, visible_sets=memo
                            )
                            if latest != original:
                                raise SourceConflict("source_version_conflict")
                            if (
                                await http_credential_epoch(
                                    scoped,
                                    self.settings.master_key,
                                    self.settings.master_key_previous,
                                    original.config,
                                )
                                != epoch
                            ):
                                raise SourceConflict("source_version_conflict")
                            fresh = await _load_slots(
                                scoped,
                                caller.tenant_id,
                                original.source_id,
                                original.credential_version,
                                self.settings.master_key,
                                original.config,
                                previous=self.settings.master_key_previous,
                            )
                            if fresh != slots:
                                raise SourceConflict("credential_missing")
                    except (SourceConflict, GatewayError, PolicyError):
                        raise GatewayError(
                            "permission_denied", "API authorization changed"
                        ) from None

                # No transaction held across outbound HTTP, then re-read all
                # current authorization before touching the raw response.
                loaded = await reader.read(
                    original.endpoint["key"], clean, max_rows=max_rows, authorize=authorize_reader
                )
                async with self.db.in_tenant(caller.tenant_id) as tx:
                    latest = await self._plan(
                        tx, caller, dataset, expected=expected, visible_sets=memo
                    )
                    if (
                        latest != original
                        or await http_credential_epoch(
                            tx,
                            self.settings.master_key,
                            self.settings.master_key_previous,
                            original.config,
                        )
                        != epoch
                    ):
                        raise GatewayError("permission_denied", "API policy or source changed")
                # Commit prior policy read before native execution. Revocations
                # can now commit while the bounded private projection operates.
                result = await _native_project(latest, loaded.records, max_rows, loaded.truncated)
                async with self.db.in_tenant(caller.tenant_id) as tx:
                    final = await self._plan(
                        tx, caller, dataset, expected=expected, visible_sets=memo
                    )
                    if (
                        final != latest
                        or await http_credential_epoch(
                            tx,
                            self.settings.master_key,
                            self.settings.master_key_previous,
                            original.config,
                        )
                        != epoch
                    ):
                        raise GatewayError("permission_denied", "API policy or source changed")
                    nbytes = len(
                        json.dumps(result.rows, ensure_ascii=False, separators=(",", ":")).encode()
                    )
                    await append_access(
                        tx,
                        replace(
                            audit,
                            principal_name=final.name,
                            status="ok",
                            duration_ms=int((SYSTEM_CLOCK.now() - started).total_seconds() * 1000),
                            datasets=({"id": str(dataset), "name": final.label},),
                            columns=tuple(
                                {
                                    "dataset": str(dataset),
                                    "column": c.name,
                                    "rule": final.decision.cols[c.id].name.lower(),
                                }
                                for c in final.dataset.columns
                                if c.name in result.columns
                            ),
                            grants=tuple(str(g) for g in final.decision.grants),
                            rows=result.row_count,
                            bytes=nbytes,
                            truncated_by=result.truncated_by,
                            authz_version=final.authz_version,
                            policy_version=final.policy_version,
                        ),
                    )
                return result
        except asyncio.CancelledError:
            # Native completion and transaction rollback precede this audit. A
            # cancelled caller receives no projected rows.
            async with self.db.in_tenant(caller.tenant_id) as tx:
                await append_access(
                    tx, replace(audit, status="cancelled", error_code="query_canceled")
                )
            raise
        except SpecFailure:
            failure = GatewayError("api_params_invalid", "invalid declared API parameters")
        except HttpFailure as exc:
            failure = GatewayError(
                "upstream_timeout"
                if exc.category == "timeout"
                else "source_unreachable"
                if exc.category in ("dns_failed", "connect_failed")
                else "http_upstream_error",
                "API read failed",
            )
        except TimeoutError:
            failure = GatewayError("upstream_timeout", "API read timed out")
        except (PolicyError, SourceConflict, EngineUnavailable):
            failure = GatewayError("permission_denied", "API service unavailable")
        except GatewayError as exc:
            failure = exc
        # Do not return raw upstream data or metadata even if this audit fails.
        async with self.db.in_tenant(caller.tenant_id) as tx:
            await append_access(tx, replace(audit, error_code=failure.code))
        raise failure
