"""Worker-owned, complete bounded file snapshot master-sync source reader.

Initial production candidate only accepts pure projection of registered immutable
Parquet scalar columns. No SQL supplied by the caller, no web session, and no
partial scan: the existing query rewrite's 10k sentinel is an explicit limit.
"""

from __future__ import annotations

import asyncio
import math
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import duckdb
from sqlglot import exp

from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.files.preflight import MAX_CELL
from datafoundation.connect.master_sync.coordinator import SourceRead, _snapshot
from datafoundation.connect.master_sync.mapping import (
    MappingError,
    MappingSpec,
    ValidatedMapping,
    authorize_mapping,
    mapping_digest,
)
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from datafoundation.engine.file_views import (
    FileBinding,
    check_bindings,
    cleanup_file_views,
    install_file_views,
)
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.engine.worker import worker_snapshot
from datafoundation.gateway.file_publisher import collect_file_entries
from datafoundation.gateway.rewrite import GatewayError, Rewritten, rewrite
from datafoundation.jobs.errors import LeaseLost
from datafoundation.jobs.registry import JobContext
from datafoundation.policy.decision import DatasetSpec, PolicyPrincipal
from datafoundation.store import Database, Tx

MAX_FILE_SNAPSHOT_BYTES = 64 * 1024 * 1024
MAX_FILE_SCALAR_CHARS = MAX_CELL  # Existing P112 imported cell bound.
MAX_FILE_READ_ROWS = 10_000
MAX_FILE_READ_BYTES = 8 * 1024 * 1024
MAX_FILE_READ_CELLS = 100_000
MAX_FILE_PLAN_BYTES = 16 * 1024 * 1024
# Conservative extra budget for Python source rows, known-state and bounded plan.
# This is a local admission prerequisite, not a global worker registration proof.
EXTRA_MEMORY_MIB = 256


@dataclass(frozen=True)
class Limits:
    max_rows: int = MAX_FILE_READ_ROWS
    max_bytes: int = MAX_FILE_READ_BYTES
    max_cells: int = MAX_FILE_READ_CELLS
    plan_bytes: int = MAX_FILE_PLAN_BYTES
    timeout_seconds: int = 60

    def __post_init__(self) -> None:
        for value, cap in (
            (self.max_rows, MAX_FILE_READ_ROWS),
            (self.max_bytes, MAX_FILE_READ_BYTES),
            (self.max_cells, MAX_FILE_READ_CELLS),
            (self.plan_bytes, MAX_FILE_PLAN_BYTES),
            (self.timeout_seconds, 120),
        ):
            if type(value) is not int or not 1 <= value <= cap:
                raise ValueError("invalid master source bounds")


@dataclass(frozen=True)
class FileProof:
    binding: FileBinding = field(repr=False)
    dataset_updated_at: datetime
    dataset: DatasetSpec
    owner: PolicyPrincipal = field(repr=False)
    mapping_hash: bytes = field(repr=False)


@dataclass(frozen=True)
class Prepared:
    proof: FileProof = field(repr=False)
    plan: Rewritten = field(repr=False)
    oversized: Rewritten | None = field(repr=False)
    names: tuple[str, ...]


async def _lease_tx(ctx: JobContext, tx: Tx) -> None:
    ctx.ensure_lease()
    current = await tx.fetchval(
        """SELECT 1 FROM df.df_jobs WHERE tenant_id=$1 AND id=$2
           AND kind='master_sync' AND status='running' AND locked_by=$3 AND attempts=$4
           AND target_id=$5 AND locked_until>=clock_timestamp() FOR SHARE""",
        ctx.job.tenant_id,
        ctx.job.id,
        ctx.job.locked_by,
        ctx.job.attempts,
        ctx.job.target_id,
    )
    if current != 1:
        raise LeaseLost(str(ctx.job.id))


async def _lease(ctx: JobContext) -> None:
    async with ctx.tenant() as tx:
        await _lease_tx(ctx, tx)


def check_supported_source(spec: MappingSpec, source_columns: Mapping[str, str]) -> None:
    # File source has no trusted declared source timestamp timezone in this
    # phase. Pure numeric/text/boolean scalar mappings are safe; no inferred
    # date/time reinterpretation, array or complex native values.
    if spec.filter_sql:
        raise MappingError("filter_not_verified")
    if any(
        fam not in {"string", "integer", "number", "boolean"} for fam in source_columns.values()
    ):
        raise MappingError("source_type_unsupported")
    if any(
        f.transform is not None and f.transform.kind in {"parse_date", "timezone"}
        for f in spec.fields
    ):
        raise MappingError("source_timezone_unavailable")
    if not source_columns or len(source_columns) > 500:
        raise MappingError("source_too_large")


def _supported(mapping: ValidatedMapping) -> None:
    check_supported_source(mapping.spec, mapping.source_columns)


def _sql(ds: DatasetSpec, names: tuple[str, ...]) -> str:
    # Construct an AST from exact authorized identifiers, never concatenate
    # filter or statement input. Normal gateway rewrite checks names again.
    query = exp.select(*(exp.column(n, quoted=True) for n in names)).from_(
        exp.Table(
            this=exp.to_identifier(ds.name, quoted=True),
            db=exp.to_identifier(ds.space, quoted=True),
        )
    )
    return query.sql(dialect="duckdb", identify=True, comments=False)


def _oversized_sql(ds: DatasetSpec, names: tuple[str, ...], cap: int) -> str:
    # Trusted resource preflight. No caller filter or arbitrary expressions:
    # one bounded witness suffices to refuse an oversized scalar before Python
    # conversion. Unicode chars use at most four bytes each.
    predicates = [
        exp.GT(
            this=exp.Length(this=exp.column(name, quoted=True)), expression=exp.Literal.number(cap)
        )
        for name in names
    ]
    condition: exp.Condition = predicates[0]
    for predicate in predicates[1:]:
        condition = exp.or_(condition, predicate)
    query = (
        exp.select(exp.Literal.number(1))
        .from_(
            exp.Table(
                this=exp.to_identifier(ds.name, quoted=True),
                db=exp.to_identifier(ds.space, quoted=True),
            )
        )
        .where(condition)
    )
    return query.sql(dialect="duckdb", identify=True, comments=False)


def _value(value: object) -> object:
    if isinstance(value, UUID):
        return str(value)
    if value is None or isinstance(value, (str, bool, int, Decimal)):
        if isinstance(value, Decimal) and not value.is_finite():
            raise MappingError("source_incomplete")
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise MappingError("source_type_unsupported")


def _verify_binding(binding: FileBinding) -> None:
    try:
        check_bindings(binding.tenant, (binding,))
    except EngineUnavailable:
        raise MappingError("source_snapshot_changed") from None


def _native(
    spec: SnapshotSpec, prepared: Prepared, limits: Limits, cancel: threading.Event
) -> tuple[dict[str, object], ...]:
    deadline = time.monotonic() + limits.timeout_seconds
    stop = threading.Event()
    binding = prepared.proof.binding
    rows: list[dict[str, object]] = []
    size = 0
    cells = 0

    def check() -> None:
        if cancel.is_set():
            raise LeaseLost()
        if time.monotonic() >= deadline:
            raise MappingError("source_too_large")

    def aborted() -> bool:
        return cancel.is_set() or time.monotonic() >= deadline

    try:
        check()
        _verify_binding(binding)
        with worker_snapshot(spec) as con:
            cursor = con.cursor()

            def interrupt() -> None:
                while not stop.wait(0.01):
                    if aborted():
                        try:
                            cursor.interrupt()
                        except Exception:  # noqa: S112 -- bounded native interrupt/close race
                            continue  # native interrupt/close race bounded by owner join

            watcher = threading.Thread(
                target=interrupt, name="df-master-read-interrupt", daemon=True
            )
            created: list[str] = []
            started = False
            try:
                watcher.start()
                started = True
                install_file_views(cursor, binding.tenant, (binding,), created, aborted)
                check()
                if prepared.oversized is not None:
                    cursor.execute(prepared.oversized.sql, dict(prepared.oversized.parameters))
                    if cursor.fetchone() is not None:
                        raise MappingError("source_too_large")
                    _verify_binding(binding)
                    check()
                cursor.execute(prepared.plan.sql, dict(prepared.plan.parameters))
                if tuple(item[0] for item in cursor.description) != prepared.names:
                    raise MappingError("source_incomplete")
                while True:
                    check()
                    item = cursor.fetchone()
                    if item is None:
                        break  # actual native EOF, never partial successful scan
                    if len(rows) >= limits.max_rows:
                        raise MappingError("source_too_large")
                    if len(item) != len(prepared.names):
                        raise MappingError("source_incomplete")
                    cells += len(item)
                    if cells > limits.max_cells:
                        raise MappingError("source_too_large")
                    values = tuple(_value(v) for v in item)
                    row = dict(zip(prepared.names, values, strict=True))
                    # Account for owned Python values, per-row dict, pointers,
                    # and list/tuple references before retaining any row.
                    size += sys.getsizeof(row) + sum(sys.getsizeof(v) for v in values) + 64
                    if size > limits.max_bytes:
                        raise MappingError("source_too_large")
                    rows.append(row)
                check()
                _verify_binding(binding)
            finally:
                stop.set()
                if started:
                    watcher.join()
                try:
                    cleanup_file_views(cursor, created)
                finally:
                    cursor.close()
        check()
        return tuple(rows)
    except (MappingError, LeaseLost):
        raise
    except duckdb.OutOfMemoryException:
        raise MappingError("source_too_large") from None
    except Exception:
        if aborted():
            check()
        raise MappingError("source_incomplete") from None


class FileSourceReader:
    def __init__(
        self, db: Database, worker: WorkerSnapshotSettings, *, limits: Limits = Limits()
    ) -> None:
        if worker.memory_mib + EXTRA_MEMORY_MIB > worker.budget_mib:
            raise EngineUnavailable("master source worker budget unavailable")
        self.db, self.worker, self.limits = db, worker, limits

    async def verify_filter(self, dataset: DatasetSpec, expression: str) -> frozenset[str]:
        if expression:
            raise MappingError("filter_not_verified")
        return frozenset()

    async def read(self, mapping: ValidatedMapping, owner: PolicyPrincipal) -> SourceRead:
        raise MappingError("source_job_required")

    async def _prepare(
        self, mapping: ValidatedMapping, owner: PolicyPrincipal, ctx: JobContext
    ) -> Prepared:
        _supported(mapping)
        if (
            ctx.db is not self.db
            or ctx.job.tenant_id != mapping.spec.tenant_id
            or ctx.job.target_id != mapping.spec.id
            or owner.user_id != mapping.spec.owner_id
        ):
            raise MappingError("permission_denied")
        await _lease(ctx)
        async with ctx.tenant() as tx:
            current, features = await _snapshot(tx, ctx.job.tenant_id, mapping.spec.owner_id)
            if current.principal != owner:
                raise MappingError("mapping_changed")
            matches = [ds for ds in current.datasets if ds.id == mapping.spec.source_dataset_id]
            if len(matches) != 1:
                raise MappingError("source_snapshot_changed")
            ds = matches[0]
            authorize_mapping(
                mapping, ds, current.principal, features, current.grants, ctx.clock.now()
            )
            names = tuple(
                c.name for c in ds.columns if c.id in mapping.required_column_ids and not c.removed
            )
            if (
                len(names) != len(set(names))
                or set(names) != set(mapping.source_columns)
                or not names
            ):
                raise MappingError("mapping_changed")
            try:
                entries, _, _ = await collect_file_entries(
                    tx, ctx.job.tenant_id, current, self.worker.data_dir
                )
                found = entries.get(f"{ds.space}.{ds.name}")
                if found is None or found.file is None or found.entry.dataset != ds:
                    raise MappingError("source_snapshot_changed")
                if found.file.identity.size > MAX_FILE_SNAPSHOT_BYTES:
                    raise MappingError("source_too_large")
                if found.entry.required_filters or found.entry.api_requires_parameters:
                    raise MappingError("filter_not_verified")
                plan = rewrite(
                    _sql(ds, names),
                    {f"{ds.space}.{ds.name}": found.entry},
                    current.principal,
                    current.grants,
                    ctx.clock.now(),
                    purpose="query",
                    max_rows=self.limits.max_rows,
                )
                if (
                    plan.visible_relations
                    or any(plan.output_masks)
                    or plan.datasets != (f"{ds.space}.{ds.name}",)
                ):
                    raise MappingError("permission_denied")
                if set(plan.referenced_columns) != {
                    (f"{ds.space}.{ds.name}", name, "visible") for name in names
                }:
                    raise MappingError("permission_denied")
                strings = tuple(n for n in names if mapping.source_columns[n] == "string")
                oversized = None
                if strings:
                    # Bound one converted row even before Python's aggregate
                    # byte accounting; P112 imported-cell char bound and never
                    # more than the per-column share of the byte budget.
                    max_chars = max(
                        1, min(MAX_FILE_SCALAR_CHARS, self.limits.max_bytes // (4 * len(names)))
                    )
                    oversized = rewrite(
                        _oversized_sql(ds, strings, max_chars),
                        {f"{ds.space}.{ds.name}": found.entry},
                        current.principal,
                        current.grants,
                        ctx.clock.now(),
                        purpose="query",
                        max_rows=1,
                    )
                    if (
                        oversized.visible_relations
                        or any(oversized.output_masks)
                        or oversized.datasets != plan.datasets
                        or not set(oversized.referenced_columns) <= set(plan.referenced_columns)
                    ):
                        raise MappingError("permission_denied")
                proof = FileProof(
                    found.file, found.dataset_updated_at, ds, owner, mapping_digest(mapping.spec)
                )
            except GatewayError:
                raise MappingError("source_incomplete") from None
        return Prepared(proof, plan, oversized, names)

    async def read_for_job(
        self, mapping: ValidatedMapping, owner: PolicyPrincipal, ctx: JobContext
    ) -> SourceRead:
        prepared = await self._prepare(mapping, owner, ctx)
        try:
            ZoneInfo(owner.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise MappingError("source_timezone_unavailable") from None
        signal = threading.Event()

        async def monitor() -> None:
            await ctx.lease_lost.wait()
            signal.set()

        watcher = asyncio.create_task(monitor())
        work = asyncio.create_task(
            asyncio.to_thread(
                _native,
                self.worker.task(ctx.job.tenant_id, ctx.job.id),
                prepared,
                self.limits,
                signal,
            )
        )
        try:
            rows = await asyncio.shield(work)
        except asyncio.CancelledError:
            signal.set()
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
        finally:
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    raise
        result = SourceRead(
            ctx.job.tenant_id,
            mapping.spec.source_dataset_id,
            rows,
            owner.timezone,
            True,
            proof=prepared.proof,
            row_limit=self.limits.max_rows,
            plan_byte_limit=self.limits.plan_bytes,
            known_limit=self.limits.max_rows,
        )
        await self.revalidate_for_job(mapping, owner, result, ctx)
        try:
            async with ctx.tenant() as tx:
                await _lease_tx(ctx, tx)
                await record(
                    tx,
                    tenant_id=ctx.job.tenant_id,
                    action="master_sync.source_read",
                    actor=Actor("member", str(owner.user_id)),
                    target_type="master_sync",
                    target_id=str(mapping.spec.id),
                    detail={
                        "dataset_id": str(result.dataset_id),
                        "rows": len(rows),
                        "policy_version": owner.policy_version,
                        "authz_version": owner.authz_version,
                    },
                )
        except LeaseLost:
            raise
        except Exception:
            raise MappingError("audit_unavailable") from None
        return result

    async def revalidate_for_job(
        self, mapping: ValidatedMapping, owner: PolicyPrincipal, source: SourceRead, ctx: JobContext
    ) -> None:
        if (
            not isinstance(source.proof, FileProof)
            or not source.complete
            or source.tenant_id != ctx.job.tenant_id
            or source.dataset_id != mapping.spec.source_dataset_id
        ):
            raise MappingError("source_incomplete")
        current = await self._prepare(mapping, owner, ctx)
        if current.proof != source.proof:
            raise MappingError("source_snapshot_changed")
        try:
            check_bindings(ctx.job.tenant_id, (current.proof.binding,))
        except EngineUnavailable:
            raise MappingError("source_snapshot_changed") from None
