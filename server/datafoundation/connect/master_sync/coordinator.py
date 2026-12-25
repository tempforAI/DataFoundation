"""Master sync service/worker composition.

Dependencies are explicit. An unavailable gateway source reader or tenant-bound
target client must prevent registration/execution, never substitute a local file
or a fabricated upstream success.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Protocol, runtime_checkable
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from datafoundation.audit.oplog import Actor, record
from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.connect.master_sync.conversion import ConversionContext, OrgResolver
from datafoundation.connect.master_sync.cron import (
    CronTicks,
    active_run,
    cancel_unclaimed_run,
    replace_slot,
)
from datafoundation.connect.master_sync.execution import ItemOutcome, UpstreamError, execute_plan
from datafoundation.connect.master_sync.mapping import (
    DeletePolicy,
    FieldMapping,
    IdentityPart,
    MappingError,
    MappingSpec,
    Transform,
    ValidatedMapping,
    authorize_mapping,
    mapping_document,
    parse_ontology,
    validate_mapping,
)
from datafoundation.connect.master_sync.planner import (
    MAX_PLAN_BYTES,
    MAX_SOURCE_ROWS,
    PreparedRow,
    build_plan,
)
from datafoundation.connect.master_sync.repository import (
    LeaseProof,
    commit_batch,
    finish_none,
    load_known,
    prepare_run,
)
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, JobRetry, LeaseLost
from datafoundation.jobs.queue import enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.jobs.schedule import ScheduleError, validate_cron
from datafoundation.policy.decision import DatasetSpec, PolicyError, PolicyPrincipal
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Tx
from datafoundation.store.db import Row
from datafoundation.tenancy.features import expand_features


class Target(Protocol):
    async def ontology(self) -> Mapping[str, object]: ...

    async def upsert(
        self, object_key: str, match: str, records: tuple[Mapping[str, object], ...]
    ) -> Mapping[str, object]: ...


@dataclass(frozen=True)
class SourceRead:
    tenant_id: UUID
    dataset_id: UUID
    rows: Iterable[Mapping[str, object]] = field(repr=False)
    source_timezone: str
    complete: bool
    proof: object | None = field(default=None, repr=False)
    row_limit: int = MAX_SOURCE_ROWS
    plan_byte_limit: int = MAX_PLAN_BYTES
    known_limit: int = MAX_SOURCE_ROWS


class SourceReader(Protocol):
    async def verify_filter(self, dataset: DatasetSpec, expression: str) -> frozenset[str]: ...

    async def read(self, mapping: ValidatedMapping, owner: PolicyPrincipal) -> SourceRead: ...


@runtime_checkable
class JobBoundSourceReader(Protocol):
    async def read_for_job(
        self, mapping: ValidatedMapping, owner: PolicyPrincipal, ctx: JobContext
    ) -> SourceRead: ...

    async def revalidate_for_job(
        self, mapping: ValidatedMapping, owner: PolicyPrincipal, source: SourceRead, ctx: JobContext
    ) -> None: ...


class AdmissionSource(Protocol):
    async def check(
        self,
        tx: Tx,
        spec: MappingSpec,
        current: Snapshot,
        features: frozenset[str],
        now: datetime,
        validated: ValidatedMapping | None = None,
    ) -> None: ...


TargetFactory = Callable[[UUID], Awaitable[Target]]
ManagedTargetFactory = Callable[[UUID], AbstractAsyncContextManager[Target]]


def _raw(value: object) -> object:
    return json.loads(value) if isinstance(value, str) else value


def _dict(value: object) -> Mapping[str, object]:
    raw = _raw(value)
    if not isinstance(raw, dict) or not all(isinstance(k, str) for k in raw):
        raise MappingError()
    return raw


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise MappingError()
    return value


def _column(value: object) -> str | tuple[str, ...] | Mapping[str, str]:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value and all(isinstance(x, str) for x in value):
        return tuple(value)
    if isinstance(value, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        return dict(value)
    raise MappingError()


def parse_spec(row: Row, tenant: UUID) -> MappingSpec:
    identity = _dict(row["identity"])
    parts = identity.get("parts")
    if set(identity) != {"mode", "parts"} or not isinstance(parts, list):
        raise MappingError()
    ip = []
    for raw in parts:
        item = _dict(raw)
        if set(item) != {"property", "column"}:
            raise MappingError()
        ip.append(IdentityPart(_string(item["property"]), _string(item["column"])))
    field_rows = _raw(row["fields"])
    if not isinstance(field_rows, list):
        raise MappingError()
    fields = []
    for raw in field_rows:
        item = _dict(raw)
        if not set(item) <= {"property", "column", "constant", "transform"} or (
            "column" in item
        ) == ("constant" in item):
            raise MappingError()
        transform = None
        if item.get("transform") is not None:
            tr = _dict(item["transform"])
            transform = Transform(
                _string(tr.get("kind")), {k: v for k, v in tr.items() if k != "kind"}
            )
        fields.append(
            FieldMapping(
                _string(item.get("property")),
                _column(item["column"]) if "column" in item else None,
                item.get("constant"),
                "constant" in item,
                transform,
            )
        )
    delete = _dict(row["delete_policy"])
    mode = _string(delete.get("mode"))
    if mode == "none" and set(delete) == {"mode"}:
        policy = DeletePolicy()
    elif mode == "mark":
        mark = _dict(delete.get("mark"))
        if set(mark) != {"property", "value"} or not set(delete) <= {
            "mode",
            "mark",
            "unmark_value",
        }:
            raise MappingError()
        policy = DeletePolicy(
            mode, _string(mark["property"]), mark["value"], delete.get("unmark_value")
        )
    else:
        raise MappingError()
    if (
        not isinstance(row["id"], UUID)
        or not isinstance(row["source_dataset_id"], UUID)
        or not isinstance(row["owner_id"], UUID)
        or type(row["batch_size"]) is not int
        or type(row["enabled"]) is not bool
    ):
        raise MappingError()
    return MappingSpec(
        tenant,
        row["id"],
        _string(row["key"]),
        _string(row["name"]),
        row["source_dataset_id"],
        _string(row["object_type"]),
        _string(identity["mode"]),
        tuple(ip),
        tuple(fields),
        row["owner_id"],
        row["batch_size"],
        _string(row["filter"]),
        policy,
        row["enabled"],
    )


def schedule_document(
    value: Mapping[str, object],
    now: datetime,
    min_interval: int,
) -> dict[str, object]:
    if value == {"type": "manual"}:
        return dict(value)
    if set(value) != {"type", "cron", "timezone"} or value["type"] != "cron":
        raise MappingError("schedule_cron_invalid")
    try:
        timezone = _string(value["timezone"])
        zone = ZoneInfo(timezone)
        expr = validate_cron(
            _string(value["cron"]), min_interval_seconds=min_interval, zone=zone, now=now
        )
    except ScheduleError as exc:
        raise MappingError(exc.code) from exc
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise MappingError("schedule_cron_invalid") from exc
    return {"type": "cron", "cron": expr, "timezone": timezone}


async def _features(tx: Tx, owner: PolicyPrincipal) -> frozenset[str]:
    rows = await tx.fetch("SELECT role_key,features FROM df.feature_grants")
    roles = owner.roles | {owner.account_role}
    return expand_features(
        owner.account_role,
        (f for row in rows if row["role_key"] in roles for f in row["features"]),
        (f for row in rows for f in row["features"]),
    )


async def _snapshot(tx: Tx, tenant: UUID, user: UUID) -> tuple[Snapshot, frozenset[str]]:
    try:
        snap = await load_snapshot_tx(tx, tenant, user, "web")
    except PolicyError as exc:
        raise MappingError("permission_denied") from exc
    return snap, await _features(tx, snap.principal)


async def _org(tx: Tx) -> OrgResolver:
    members: dict[str, list[UUID]] = {}
    for row in await tx.fetch("SELECT id,email FROM df.org_members WHERE status='active'"):
        if row["email"]:
            members.setdefault(str(row["email"]).strip().lower(), []).append(row["id"])
    rows = {
        r["id"]: r for r in await tx.fetch("SELECT id,parent_id,name,code FROM df.org_departments")
    }
    departments: dict[str, set[UUID]] = {}
    for dept, row in rows.items():
        if row["code"]:
            departments.setdefault(str(row["code"]), set()).add(dept)
        names = []
        ancestor = dept
        seen = set()
        while ancestor is not None:
            if ancestor in seen or ancestor not in rows:
                raise MappingError("organization_unavailable")
            seen.add(ancestor)
            current = rows[ancestor]
            names.append(str(current["name"]))
            ancestor = current["parent_id"]
        departments.setdefault("/".join(reversed(names)), set()).add(dept)
    return OrgResolver(
        {k: tuple(v) for k, v in members.items()}, {k: tuple(v) for k, v in departments.items()}
    )


@dataclass(frozen=True)
class RunCreated:
    run_id: UUID
    job_id: UUID


class MasterSyncCoordinator:
    def __init__(
        self,
        db: Database,
        targets: TargetFactory | None,
        source: SourceReader,
        *,
        clock: Clock = SYSTEM_CLOCK,
        min_interval: int = 60,
        managed_targets: ManagedTargetFactory | None = None,
        admission: AdmissionSource | None = None,
    ) -> None:
        if targets is None and managed_targets is None:
            raise ValueError("master target factory required")
        self.db, self.targets, self.source = db, targets, source
        self.managed_targets = managed_targets
        self.admission = admission
        self.clock, self.min_interval = clock, min_interval
        # Pure metadata collaborator only. No registry or production capability
        # is activated by constructing this object.
        self.cron_ticks = CronTicks(self.cron_admit)

    async def cron_admit(self, tx: Tx, tenant: UUID, row: Row, now: datetime) -> None:
        if self.admission is None:
            raise MappingError("mapping_invalid")
        # A saved cadence may no longer satisfy this worker's current deployment limit.
        schedule_document(_dict(row["schedule"]), now, self.min_interval)
        spec = parse_spec(row, tenant)
        owner, features = await _snapshot(tx, tenant, spec.owner_id)
        await self.admission.check(tx, spec, owner, features, now)

    @asynccontextmanager
    async def _target_for_job(self, tenant: UUID) -> AsyncIterator[Target]:
        """Only the independently owned worker target has a closing lifecycle."""
        if self.managed_targets is not None:
            async with self.managed_targets(tenant) as target:
                yield target
        else:
            if self.targets is None:
                raise JobFailed("zens_unavailable")
            # Server runtime owns its shared client; never close it here.
            yield await self.targets(tenant)

    async def _validate(
        self,
        spec: MappingSpec,
        actor: UUID,
        target: Target,
    ) -> tuple[ValidatedMapping, DatasetSpec, PolicyPrincipal, OrgResolver]:
        async with self.db.in_tenant(spec.tenant_id) as tx:
            owner, features = await _snapshot(tx, spec.tenant_id, spec.owner_id)
            operator, operator_features = await _snapshot(tx, spec.tenant_id, actor)
            if "df.master_sync.manage" not in operator_features:
                raise MappingError("permission_denied")
            ds = next((d for d in owner.datasets if d.id == spec.source_dataset_id), None)
            if ds is None:
                raise MappingError()
            organizations = await _org(tx)
        reply = await target.ontology()
        if type(reply.get("seq")) is not int or int(str(reply["seq"])) <= 0:
            raise MappingError()
        ontology = parse_ontology(reply.get("doc"), spec.object_type)
        filter_refs = (
            await self.source.verify_filter(ds, spec.filter_sql) if spec.filter_sql else frozenset()
        )
        vm = validate_mapping(spec, ds, ontology, filter_columns=filter_refs)
        authorize_mapping(vm, ds, owner.principal, features, owner.grants, self.clock.now())
        # A non-owner configuring another person cannot use their identity as a data-read bypass.
        if actor != spec.owner_id and operator.principal.account_role != "owner":
            authorize_mapping(
                ValidatedMapping(
                    replace_spec_owner(vm, actor),
                    vm.object,
                    vm.source_columns,
                    vm.required_column_ids,
                    vm.match,
                ),
                ds,
                operator.principal,
                operator_features,
                operator.grants,
                self.clock.now(),
            )
        return vm, ds, owner.principal, organizations

    async def save(
        self,
        spec: MappingSpec,
        actor: UUID,
        schedule: Mapping[str, object],
        *,
        update: bool = False,
        cron_authorized: bool = False,
        if_updated_at: datetime | None = None,
    ) -> UUID:
        cron_requested = schedule.get("type") == "cron"
        if cron_requested and (not cron_authorized or self.admission is None):
            raise MappingError("schedule_cron_invalid")
        async with self.db.in_tenant(spec.tenant_id) as tx:
            _actor, features = await _snapshot(tx, spec.tenant_id, actor)
            if "df.master_sync.manage" not in features:
                raise MappingError("permission_denied")
            if cron_requested and schedule.get("timezone") is None:
                zone = await tx.fetchval("SELECT timezone FROM df.org_snapshots")
                if not isinstance(zone, str):
                    raise MappingError("schedule_cron_invalid")
                schedule = {**schedule, "timezone": zone}
        normalized_schedule = schedule_document(schedule, self.clock.now(), self.min_interval)
        if self.targets is None:
            raise MappingError("zens_unavailable")
        target = await self.targets(spec.tenant_id)
        vm, ds, _owner, _orgs = await self._validate(spec, actor, target)
        spec = vm.spec
        doc = mapping_document(spec)
        async with self.db.in_tenant(spec.tenant_id) as tx:
            # Recheck owner and actor in the same version-locked tenant transaction.
            owner, features = await _snapshot(tx, spec.tenant_id, spec.owner_id)
            operator, operator_features = await _snapshot(tx, spec.tenant_id, actor)
            if "df.master_sync.manage" not in operator_features:
                raise MappingError("permission_denied")
            latest = next((d for d in owner.datasets if d.id == ds.id), None)
            if latest != ds:
                raise MappingError("mapping_changed")
            authorize_mapping(vm, ds, owner.principal, features, owner.grants, self.clock.now())
            if self.admission is not None:
                await self.admission.check(tx, spec, owner, features, self.clock.now(), vm)
            if actor != spec.owner_id and operator.principal.account_role != "owner":
                authorize_mapping(
                    ValidatedMapping(
                        replace_spec_owner(vm, actor),
                        vm.object,
                        vm.source_columns,
                        vm.required_column_ids,
                        vm.match,
                    ),
                    ds,
                    operator.principal,
                    operator_features,
                    operator.grants,
                    self.clock.now(),
                )
            cron_changed = cron_requested
            preserve_slot = False
            if update:
                old = await tx.fetchrow(
                    """SELECT id,key,owner_id,enabled,state,schedule,updated_at
                       FROM df.master_syncs WHERE id=$1 FOR UPDATE""",
                    spec.id,
                )
                if old is None or old["key"] != spec.key:
                    raise MappingError("master_sync_not_found")
                previous_schedule = _dict(old["schedule"])
                cron_changed = cron_requested or previous_schedule.get("type") == "cron"
                if cron_changed and if_updated_at is None:
                    raise MappingError("version_conflict")
                if if_updated_at is not None and old["updated_at"] != if_updated_at:
                    raise MappingError("version_conflict")
                if cron_changed:
                    if not spec.enabled:
                        await cancel_unclaimed_run(tx, spec.tenant_id, spec.id)
                    elif await active_run(tx, spec.id):
                        raise MappingError("master_sync_running")
                    preserve_slot = (
                        previous_schedule == normalized_schedule
                        and bool(old["enabled"])
                        and old["state"] == "ok"
                        and spec.enabled
                        and old["owner_id"] == spec.owner_id
                    )
                elif await tx.fetchval(
                    """SELECT EXISTS(SELECT 1 FROM df.master_sync_runs WHERE master_sync_id=$1
                                     AND status IN ('queued','running'))""",
                    spec.id,
                ):
                    raise MappingError("master_sync_running")
            values = (
                spec.id,
                spec.tenant_id,
                spec.key,
                spec.name,
                spec.source_dataset_id,
                spec.object_type,
                json.dumps(doc["identity"]),
                json.dumps(doc["fields"]),
                spec.filter_sql,
                json.dumps(normalized_schedule),
                json.dumps(doc["delete_policy"]),
                spec.batch_size,
                spec.enabled,
                spec.owner_id,
                actor,
            )
            if update:
                await tx.execute(
                    """UPDATE df.master_syncs SET name=$4,source_dataset_id=$5,object_type=$6,
                       identity=$7::jsonb,fields=$8::jsonb,filter=$9,schedule=$10::jsonb,
                       delete_policy=$11::jsonb,batch_size=$12,enabled=$13,owner_id=$14,
                       updated_at=clock_timestamp(),state='ok',invalid_reason=NULL
                       WHERE id=$1 AND tenant_id=$2 AND key=$3""",
                    *values[:-1],
                )
            else:
                await tx.execute(
                    """INSERT INTO df.master_syncs(id,tenant_id,key,name,source_dataset_id,
                      object_type,identity,fields,filter,schedule,delete_policy,batch_size,
                      enabled,owner_id,created_by)
                      VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb,$9,$10::jsonb,$11::jsonb,
                             $12,$13,$14,$15)""",
                    *values,
                )
            if cron_changed:
                await replace_slot(
                    tx,
                    spec.tenant_id,
                    spec.id,
                    normalized_schedule,
                    enabled=spec.enabled,
                    preserve=preserve_slot,
                )
            await record(
                tx,
                tenant_id=spec.tenant_id,
                action="master_sync.update" if update else "master_sync.create",
                actor=Actor("member", str(actor)),
                target_type="master_sync",
                target_id=str(spec.id),
                after={
                    "source_dataset_id": str(spec.source_dataset_id),
                    "object_type": spec.object_type,
                    "enabled": spec.enabled,
                },
            )
        return spec.id

    async def enqueue_run(
        self,
        tenant: UUID,
        actor: UUID,
        mapping_id: UUID,
        *,
        full: bool = False,
    ) -> RunCreated:
        async with self.db.in_tenant(tenant) as tx:
            _actor, features = await _snapshot(tx, tenant, actor)
            if "df.master_sync.manage" not in features:
                raise MappingError("permission_denied")
            row = await tx.fetchrow(
                "SELECT * FROM df.master_syncs WHERE id=$1 FOR UPDATE", mapping_id
            )
            if row is None:
                raise MappingError("master_sync_not_found")
            if not row["enabled"] or row["state"] != "ok":
                raise MappingError("mapping_invalid")
            if self.admission is not None:
                spec = parse_spec(row, tenant)
                owner, owner_features = await _snapshot(tx, tenant, spec.owner_id)
                await self.admission.check(tx, spec, owner, owner_features, self.clock.now())
            if _dict(row["schedule"]).get("type") == "cron":
                if await active_run(tx, mapping_id):
                    raise MappingError("master_sync_running")
            elif await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.master_sync_runs WHERE master_sync_id=$1
                                 AND status IN ('queued','running'))""",
                mapping_id,
            ):
                raise MappingError("master_sync_running")
            run_id = uuid4()
            job = await enqueue(
                tx,
                tenant_id=tenant,
                kind="master_sync",
                target_id=mapping_id,
                idempotency_key=f"master_sync:{mapping_id}:{run_id}",
                dedupe_key=f"master_sync:{mapping_id}",
                requested_by=actor,
                priority=10,
                payload={"run_id": str(run_id)},
            )
            if job is None:
                raise MappingError("master_sync_running")
            await tx.execute(
                """INSERT INTO df.master_sync_runs(id,tenant_id,master_sync_id,trigger,
                   full_reconcile,status,job_id,requested_by)
                   VALUES($1,$2,$3,'manual',$4,'queued',$5,$6)""",
                run_id,
                tenant,
                mapping_id,
                full,
                job,
                actor,
            )
            await record(
                tx,
                tenant_id=tenant,
                action="master_sync.run",
                actor=Actor("member", str(actor)),
                target_type="master_sync",
                target_id=str(mapping_id),
                detail={"run_id": str(run_id), "full": full},
            )
        return RunCreated(run_id, job)

    async def _lease(self, ctx: JobContext) -> None:
        ctx.ensure_lease()
        async with ctx.tenant() as tx:
            current = await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.df_jobs WHERE id=$1 AND status='running'
                   AND locked_by=$2 AND attempts=$3 AND locked_until>=clock_timestamp())""",
                ctx.job.id,
                ctx.job.locked_by,
                ctx.job.attempts,
            )
        if not current:
            raise LeaseLost(str(ctx.job.id))

    async def handler(self, ctx: JobContext) -> Mapping[str, object]:
        tenant, mapping_id = ctx.job.tenant_id, ctx.job.target_id
        try:
            if set(ctx.job.payload) != {"run_id"}:
                raise ValueError
            run_id = UUID(str(ctx.job.payload["run_id"]))
        except (ValueError, KeyError) as exc:
            raise JobFailed("mapping_invalid") from exc
        await self._lease(ctx)
        lease = LeaseProof(ctx.job.locked_by, ctx.job.attempts)
        async with ctx.tenant() as tx:
            row = await tx.fetchrow("SELECT * FROM df.master_syncs WHERE id=$1", mapping_id)
            run = await tx.fetchrow(
                """SELECT * FROM df.master_sync_runs WHERE id=$1 AND master_sync_id=$2
                   AND job_id=$3 FOR UPDATE""",
                run_id,
                mapping_id,
                ctx.job.id,
            )
            if row is None or run is None or not row["enabled"] or row["state"] != "ok":
                raise JobNotNeeded("mapping_disabled")
            if run["status"] not in {"queued", "running"}:
                raise JobNotNeeded("run_unavailable")
            await tx.execute(
                """UPDATE df.master_sync_runs SET status='running',
                   started_at=COALESCE(started_at,clock_timestamp()) WHERE id=$1""",
                run_id,
            )
            spec = parse_spec(row, tenant)
            full = bool(run["full_reconcile"])
        try:
            async with self._target_for_job(tenant) as target:
                vm, ds, owner, organizations = await self._validate(spec, spec.owner_id, target)
                source = (
                    await self.source.read_for_job(vm, owner, ctx)
                    if isinstance(self.source, JobBoundSourceReader)
                    else await self.source.read(vm, owner)
                )
                if not source.complete or source.tenant_id != tenant or source.dataset_id != ds.id:
                    raise MappingError("source_incomplete")
                async with ctx.tenant() as tx:
                    timezone = await tx.fetchval("SELECT timezone FROM df.org_snapshots")
                if not isinstance(timezone, str):
                    raise MappingError("organization_unavailable")
                known = await load_known(self.db, tenant, spec.id, limit=source.known_limit)
                # Actual upstream authorization rechecked before any external write.
                plan = build_plan(
                    vm,
                    source.rows,
                    ConversionContext(
                        ctx.clock.now(), source.source_timezone, timezone, organizations
                    ),
                    known,
                    full=full,
                    row_limit=source.row_limit,
                    byte_limit=source.plan_byte_limit,
                )
                await self._lease(ctx)
                if isinstance(self.source, JobBoundSourceReader):
                    await self.source.revalidate_for_job(vm, owner, source, ctx)
                checkpoint = await prepare_run(self.db, vm, run_id, ctx.job.id, plan, lease=lease)

                async def authorize_current() -> None:
                    await self._lease(ctx)
                    async with ctx.tenant() as tx:
                        current_row = await tx.fetchrow(
                            "SELECT * FROM df.master_syncs WHERE id=$1", spec.id
                        )
                        if (
                            current_row is None
                            or not current_row["enabled"]
                            or current_row["state"] != "ok"
                            or parse_spec(current_row, tenant) != spec
                            or current_row["updated_at"] != row["updated_at"]
                        ):
                            raise MappingError("mapping_changed")
                        current, features = await _snapshot(tx, tenant, spec.owner_id)
                        latest = next((d for d in current.datasets if d.id == ds.id), None)
                        if latest != ds or current.principal != owner:
                            raise MappingError("mapping_changed")
                        authorize_mapping(
                            vm, ds, current.principal, features, current.grants, ctx.clock.now()
                        )
                        if await _org(tx) != organizations:
                            raise MappingError("mapping_changed")
                    if isinstance(self.source, JobBoundSourceReader):
                        await self.source.revalidate_for_job(vm, owner, source, ctx)

                async def send(
                    key: str, match: str, batch: tuple[PreparedRow, ...]
                ) -> Mapping[str, object]:
                    await authorize_current()
                    return await target.upsert(key, match, tuple(row.data for row in batch))

                async def commit(
                    batch: tuple[PreparedRow, ...],
                    outcomes: tuple[ItemOutcome, ...],
                    boundary: bytes,
                ) -> None:
                    await self._lease(ctx)
                    await commit_batch(
                        self.db,
                        vm,
                        run_id,
                        ctx.job.id,
                        plan,
                        batch,
                        outcomes,
                        boundary,
                        lease=lease,
                    )

                await execute_plan(
                    vm,
                    plan,
                    send,
                    commit,
                    checkpoint=checkpoint,
                    stored_fingerprint=plan.fingerprint,
                )
            # Finish only after worker ownership is closed; a close error or
            # cancellation must not overwrite a previously completed run.
            await authorize_current()
            await finish_none(self.db, vm, run_id, ctx.job.id, plan, lease=lease)
        except MappingError as exc:
            await self._lease(ctx)
            async with ctx.tenant() as tx:
                await tx.execute(
                    """UPDATE df.master_sync_runs SET status='failed',error_code=$2,
                       finished_at=clock_timestamp() WHERE id=$1""",
                    run_id,
                    exc.code,
                )
                if exc.code in {"mapping_invalid", "mapping_changed", "source_snapshot_changed"}:
                    await tx.execute(
                        "UPDATE df.master_syncs SET state='invalid' WHERE id=$1", spec.id
                    )
            raise JobFailed(exc.code) from None
        except UpstreamError as exc:
            if exc.status == 403 or exc.status in {400, 404, 422}:
                await self._lease(ctx)
                async with ctx.tenant() as tx:
                    await tx.execute(
                        """UPDATE df.master_sync_runs SET status='failed',error_code=$2,
                           finished_at=clock_timestamp() WHERE id=$1""",
                        run_id,
                        exc.code,
                    )
                    if exc.status == 404:
                        await tx.execute(
                            "UPDATE df.master_syncs SET state='invalid' WHERE id=$1", spec.id
                        )
                raise JobFailed(exc.code) from None
            raise JobRetry("zens_unavailable") from None
        return {"run_id": str(run_id), "source_rows": plan.source_rows}

    async def followup(self, tx: Tx, ctx: JobContext, status: str) -> None:
        if status not in {"failed", "canceled"}:
            return
        await tx.execute(
            """UPDATE df.master_sync_runs SET status=$2,error_code='job_terminated',
               finished_at=clock_timestamp() WHERE job_id=$1 AND status IN ('queued','running')""",
            ctx.job.id,
            status,
        )

    def register(self, registry: Registry, *, cron_enabled: bool = False) -> None:
        async def cron_followup(tx: Tx, ctx: JobContext, status: str) -> None:
            await self.followup(tx, ctx, status)
            if ctx.job.target_id is not None:
                await self.cron_ticks.consume_due(tx, ctx.job.tenant_id, ctx.job.target_id)

        registry.register(
            "master_sync",
            self.handler,
            timeout=timedelta(hours=1),
            followup=cron_followup if cron_enabled else self.followup,
        )


def replace_spec_owner(mapping: ValidatedMapping, actor: UUID) -> MappingSpec:
    return replace(mapping.spec, owner_id=actor)
