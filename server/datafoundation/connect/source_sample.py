"""Bounded, manager-only PostgreSQL source-object previews (06 §3.4).

No arbitrary SQL, no model or agent caller, and no business values persisted.
A direct registered dataset cannot use this path to bypass its row/column policy.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg
from sqlglot import exp

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Secret, Settings
from datafoundation.policy.decision import ColumnRule, PolicyError, decide, decide_resource
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx
from datafoundation.store.sealing import DecryptError
from datafoundation.tenancy.principal import Principal

from . import postgres
from .credentials import read_credential_epoch
from .direct_generation import binding_identity, invalid_originals, original_discovery
from .egress import EgressPolicy, Rule, policy_from_settings
from .native_identity import (
    DB_IDENTITY_SQL,
    MAX_OID,
    BoundIdentity,
    RelationIdentity,
    parse_bound,
    read_database_identity,
)
from .repository import SourceConflict, load_password
from .service import _active, _feature, _fingerprint, _policy_snapshot, _row
from .source import PostgresConfig, parse_database_config
from .source_slots import SOURCE_SLOTS, SourceBusy, SourceCloseUnconfirmed

# Only original pg_catalog scalar types, never extension/user-defined types,
# domains, arrays, arbitrary casts or functions supplied by the source.
_TYPES = {
    "boolean": "bool",
    "smallint": "int2",
    "integer": "int4",
    "bigint": "int8",
    "numeric": "numeric",
    "real": "float4",
    "double precision": "float8",
    "text": "text",
    "character varying": "varchar",
    "character": "bpchar",
    "date": "date",
    "time without time zone": "time",
    "timestamp without time zone": "timestamp",
    "timestamp with time zone": "timestamptz",
    "interval": "interval",
    "money": "money",
    "uuid": "uuid",
    "json": "json",
    "jsonb": "jsonb",
    "bytea": "bytea",
}


class SampleFailure(RuntimeError):
    def __init__(self, code: str = "source_object_not_found") -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SampleColumn:
    name: str
    logical_type: str
    native_type: str


@dataclass(frozen=True)
class SamplePlan:
    source: UUID
    object_id: UUID
    batch: UUID
    generation: str
    stamp: datetime
    credential_version: int
    schema: str
    table: str
    config: PostgresConfig = field(repr=False)
    policy: EgressPolicy
    authz_version: int
    policy_version: int
    concurrency: int
    columns: tuple[SampleColumn, ...]
    columns_truncated: bool
    native_identity: BoundIdentity = field(repr=False)


@dataclass(frozen=True)
class SampleResult:
    columns: tuple[SampleColumn, ...]
    rows: tuple[tuple[str | None, ...], ...] = field(repr=False)
    truncated: bool = False


class SampleAdmission:
    """Single server process, bounded member/source slots and sample rate."""

    def __init__(self) -> None:
        self.active = 0
        self.by_member: dict[tuple[UUID, UUID], int] = {}
        self.by_source: dict[tuple[UUID, UUID], int] = {}
        self.rates: dict[tuple[UUID, UUID], deque[float]] = {}

    def acquire(self, p: Principal, plan: SamplePlan) -> None:
        now = time.monotonic()
        member, source = (p.tenant_id, p.user_id), (p.tenant_id, plan.source)
        if len(self.rates) >= 10_000 and member not in self.rates:
            for key, values in list(self.rates.items()):
                if not values or values[-1] <= now - 60:
                    self.rates.pop(key)
            if len(self.rates) >= 10_000:
                raise SampleFailure("source_busy")
        rate = self.rates.setdefault(member, deque())
        while rate and rate[0] <= now - 60:
            rate.popleft()
        if len(rate) >= 60:
            raise SampleFailure("too_many_requests")
        rate.append(now)
        if (
            self.active >= 8
            or self.by_member.get(member, 0) >= 2
            or self.by_source.get(source, 0) >= plan.concurrency
        ):
            raise SampleFailure("source_busy")
        self.active += 1
        self.by_member[member] = self.by_member.get(member, 0) + 1
        self.by_source[source] = self.by_source.get(source, 0) + 1

    def release(self, p: Principal, plan: SamplePlan) -> None:
        self.active -= 1
        for group, key in (
            (self.by_member, (p.tenant_id, p.user_id)),
            (self.by_source, (p.tenant_id, plan.source)),
        ):
            if group[key] <= 1:
                group.pop(key)
            else:
                group[key] -= 1


async def _registered_visible(
    tx: Tx,
    p: Principal,
    snapshot: Snapshot,
    source: UUID,
    schema: str,
    table: str,
    version: int,
    identity: BoundIdentity,
) -> frozenset[str] | None:
    rows = await tx.fetch(
        """SELECT id,origin,physical->>'schema' AS schema_name,
        physical->>'table' AS table_name,physical::text,schema_drift::text,
        required_filters FROM df.datasets
        WHERE tenant_id=$1 AND source_id=$2 AND kind='federated' ORDER BY id LIMIT 2001""",
        p.tenant_id,
        source,
    )
    if len(rows) > 2000 or any(row["origin"] != "table" for row in rows):
        # No verified lineage for stored view SQL.
        raise SampleFailure()
    matched = [row for row in rows if (row["schema_name"], row["table_name"]) == (schema, table)]
    if not matched:
        return None
    originals: set[UUID] = set()
    for row in matched:
        evidence = original_discovery(row["physical"], version)
        if (
            evidence is None
            or row["schema_drift"] is not None
            or binding_identity(row["physical"], version) != identity
        ):
            raise SampleFailure()
        originals.add(evidence)
    if await invalid_originals(tx, p.tenant_id, source, version, originals):
        raise SampleFailure()
    by_id = {ds.id: ds for ds in snapshot.datasets}
    policies = {}
    for item in matched:
        ds = by_id.get(item["id"])
        if ds is None or item["required_filters"]:
            raise SampleFailure()
        rule = decide(snapshot.principal, ds, "query", snapshot.grants, SYSTEM_CLOCK.now())
        if not rule.allowed or rule.rows != exp.true() or rule.relations:
            # Source sample has no policy row predicate or inherited set
            # installation. Never use it to bypass a registered restriction.
            raise SampleFailure()
        policies[ds.id] = rule
    columns = await tx.fetch(
        """SELECT id,dataset_id,name,source_column,sensitivity,removed_at,
        sensitivity_pending,suspected_credential,is_system FROM df.dataset_columns
        WHERE tenant_id=$1 AND dataset_id=ANY($2::uuid[]) LIMIT 100001""",
        p.tenant_id,
        list(policies),
    )
    if len(columns) > 100_000:
        raise SampleFailure()
    allowed: dict[UUID, set[str]] = {id: set() for id in policies}
    blocked: set[str] = set()
    for col in columns:
        raw = col["source_column"] or col["name"]
        rule = policies[col["dataset_id"]]
        if (
            col["sensitivity"] == "secret"
            or col["removed_at"] is not None
            or col["sensitivity_pending"]
            or col["suspected_credential"]
            or col["is_system"]
            or rule.cols.get(col["id"], ColumnRule.HIDDEN) != ColumnRule.VISIBLE
        ):
            blocked.add(raw)
        else:
            allowed[col["dataset_id"]].add(raw)
    # An omitted column in any registered alias is not implicitly visible.
    return frozenset(set.intersection(*allowed.values()) - blocked)


async def _plan(tx: Tx, p: Principal, source: UUID, obj: UUID, settings: Settings) -> SamplePlan:
    # Tenant before session/source locks; recheck both after acquiring them.
    await _feature(tx, p)
    await tx.fetchval(
        "SELECT id FROM df.web_sessions WHERE tenant_id=$1 AND id=$2 FOR SHARE",
        p.tenant_id,
        p.session_id,
    )
    await _active(tx, p)
    snapshot = await _policy_snapshot(tx, p)
    now = SYSTEM_CLOCK.now()
    if not decide_resource(
        snapshot.principal, "source", str(source), "manage", snapshot.grants, now
    ):
        raise SampleFailure()
    row = await _row(tx, source, locked=True)
    version = row["config_version"]
    if (
        row["type"] != "postgresql"
        or row["lifecycle"] == "disabled"
        or row["connectivity_status"] != "ok"
        or row["connectivity_config_version"] != version
    ):
        raise SampleFailure()
    discovered = await tx.fetchrow(
        """SELECT id,config_version,truncated FROM df.source_discoveries
        WHERE tenant_id=$1 AND source_id=$2 AND status='succeeded'
        ORDER BY seq DESC LIMIT 1""",
        p.tenant_id,
        source,
    )
    if discovered is None or discovered["truncated"] or discovered["config_version"] != version:
        raise SampleFailure()
    meta = await tx.fetchrow(
        """SELECT schema_name,object_name,object_kind,native_identity::text FROM df.source_objects
        WHERE tenant_id=$1 AND discovery_id=$2 AND id=$3""",
        p.tenant_id,
        discovered["id"],
        obj,
    )
    if meta is None or meta["object_kind"] != "table":
        raise SampleFailure()
    identity = parse_bound(meta["native_identity"], version)
    if identity is None:
        raise SampleFailure()
    schema, table = meta["schema_name"], meta["object_name"]
    if schema in {"information_schema", "df"} or schema.startswith("pg_"):
        raise SampleFailure()
    config = parse_database_config(
        "postgresql",
        "single" if settings.deploy_mode == "single" else "saas",
        json.loads(row["config"]),
    )
    if not isinstance(config, PostgresConfig) or schema not in config.schemas:
        raise SampleFailure()
    visible = await _registered_visible(tx, p, snapshot, source, schema, table, version, identity)
    raw = await tx.fetch(
        """SELECT name,logical_type,native_type FROM df.source_object_columns
        WHERE tenant_id=$1 AND object_id=$2 ORDER BY ordinal LIMIT 1001""",
        p.tenant_id,
        obj,
    )
    if len(raw) > 1000:
        raise SampleFailure()
    candidates = [
        SampleColumn(c["name"], c["logical_type"], c["native_type"])
        for c in raw
        if c["native_type"] in _TYPES and (visible is None or c["name"] in visible)
    ]
    if not candidates:
        raise SampleFailure()
    rules = await tx.fetch(
        """SELECT kind,host,cidr::text FROM df.tenant_egress_rules
        WHERE expires_at IS NULL OR expires_at>clock_timestamp() ORDER BY id"""
    )
    egress = policy_from_settings(
        settings,
        platform_allow=tuple(
            Rule.parse(r["host"] or r["cidr"]) for r in rules if r["kind"] == "allow"
        ),
        platform_restrict=tuple(
            Rule.parse(r["host"] or r["cidr"]) for r in rules if r["kind"] == "restrict"
        ),
    )
    return SamplePlan(
        source,
        obj,
        discovered["id"],
        _fingerprint(row),
        row["updated_at"],
        row["credential_version"],
        schema,
        table,
        config,
        egress,
        snapshot.principal.authz_version,
        snapshot.principal.policy_version,
        row["max_concurrency"],
        tuple(candidates[:50]),
        len(candidates) > 50,
        identity,
    )


def _ident(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name or len(name.encode()) > 63:
        raise SampleFailure()
    return '"' + name.replace('"', '""') + '"'


_IDENTITY = """
SELECT c.oid::bigint AS relation_oid,c.reltype::bigint AS row_type_oid,c.relkind::text,
pg_catalog.has_table_privilege(c.oid,'SELECT') AS readable
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname=$1 AND c.relname=$2
"""
_LOCKED = """SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_locks
 WHERE pid=pg_catalog.pg_backend_pid() AND locktype='relation'
 AND relation::bigint=$1 AND mode='AccessShareLock' AND granted)"""
_COLUMNS = """
SELECT col.column_name,col.data_type,col.udt_name,col.udt_schema,col.domain_name,
       col.numeric_precision,col.numeric_scale,a.attgenerated::text
FROM information_schema.columns col
JOIN pg_catalog.pg_namespace n ON n.nspname=col.table_schema
JOIN pg_catalog.pg_class c ON c.relnamespace=n.oid AND c.relname=col.table_name
JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attname=col.column_name
WHERE col.table_schema=$1 AND col.table_name=$2 AND a.attnum>0 AND NOT a.attisdropped
ORDER BY col.ordinal_position LIMIT 1001
"""


def _expressions(columns: tuple[SampleColumn, ...]) -> str:
    result = []
    for col in columns:
        ident = "t." + _ident(col.name)
        if col.native_type == "bytea":
            result += [
                f"CASE WHEN {ident} IS NULL THEN NULL ELSE '<binary ' || "
                f"pg_catalog.octet_length({ident})::pg_catalog.text || ' bytes>' END",
                "false",
            ]
        else:
            result += [
                f"pg_catalog.left({ident}::pg_catalog.text,200)",
                f"coalesce(pg_catalog.char_length({ident}::pg_catalog.text)>200,false)",
            ]
    return ",".join(result)


def _sample_statement(plan: SamplePlan) -> str:
    relation = f"{_ident(plan.schema)}.{_ident(plan.table)}"
    # The relation occurs exactly once in a singleton LEFT JOIN. Even an
    # empty substitute has its actual parsed row type, so schema rename ABA
    # cannot silently produce the wrong empty result or reveal other rows.
    return f"""SELECT t.tableoid::bigint,pg_catalog.pg_typeof(t.*)::oid::bigint,
        {_expressions(plan.columns)}
      FROM (VALUES (1)) df_guard(dummy) LEFT JOIN ONLY {relation} AS t ON true
      WHERE 1/(CASE WHEN pg_catalog.pg_typeof(t.*)::oid::bigint=$2::bigint
        AND (t.tableoid IS NULL OR t.tableoid::bigint=$3::bigint)
        AND (SELECT system_identifier FROM ({DB_IDENTITY_SQL}) df_identity
             WHERE database_oid=$4::bigint)=$5::text
        AND pg_catalog.current_setting('transaction_read_only')='on'
        AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname <> ALL($6::text[])
            AND (c.relname=ANY($7::text[]) OR
                (n.nspname='df' AND c.relname='df_schema_migrations')))
        THEN 1 ELSE 0 END)=1 LIMIT $1"""  # noqa: S608


async def _remote_sample(plan: SamplePlan, password: Secret, limit: int) -> SampleResult:
    conn: Any = None
    try:
        async with asyncio.timeout(12):
            conn = await postgres._connect(plan.config, password, plan.policy, statement_timeout=5)
            async with conn.transaction(readonly=True):
                await postgres._deny_internal_database(conn)
                relation = f"{_ident(plan.schema)}.{_ident(plan.table)}"
                # Exact metadata identifiers only. Lock before validating the
                # relation/type identity, guarding DDL races. ONLY disallows
                # inherited/foreign partitions and unknown views.
                await conn.execute(f"LOCK TABLE ONLY {relation} IN ACCESS SHARE MODE")  # noqa: S608
                identity = await conn.fetchrow(_IDENTITY, plan.schema, plan.table)
                if identity is None or identity["relkind"] != "r" or not identity["readable"]:
                    raise SampleFailure()
                actual_db = await read_database_identity(conn)
                relation_identity = RelationIdentity.parse(actual_db, identity["relation_oid"])
                row_type = identity["row_type_oid"]
                if (
                    relation_identity is None
                    or relation_identity.bind(plan.native_identity.config_version)
                    != plan.native_identity
                    or type(row_type) is not int
                    or not 1 <= row_type <= MAX_OID
                    or not await conn.fetchval(_LOCKED, identity["relation_oid"])
                ):
                    raise SampleFailure()
                actual = await conn.fetch(_COLUMNS, plan.schema, plan.table)
                if len(actual) > 1000:
                    raise SampleFailure()
                by_name = {row["column_name"]: row for row in actual}
                for col in plan.columns:
                    raw = by_name.get(col.name)
                    if (
                        raw is None
                        or raw["data_type"] != col.native_type
                        or raw["udt_schema"] != "pg_catalog"
                        or raw["udt_name"] != _TYPES[col.native_type]
                        or raw["domain_name"] is not None
                        or raw["attgenerated"] == "v"
                        or postgres._logical(
                            raw["data_type"],
                            raw["udt_name"],
                            raw["numeric_precision"],
                            raw["numeric_scale"],
                        )
                        != col.logical_type
                    ):
                        raise SampleFailure()
                database = relation_identity.database
                rows = await conn.fetch(
                    _sample_statement(plan),
                    limit + 1,
                    row_type,
                    relation_identity.relation_oid,
                    database.database_oid,
                    database.system_identifier,
                    list(postgres._SYSTEM),
                    list(postgres._SIGNATURES),
                )
                real = []
                for row in rows:
                    if row[1] != row_type:
                        raise SampleFailure()
                    if row[0] is None:
                        if len(rows) != 1:
                            raise SampleFailure()
                        continue
                    if row[0] != relation_identity.relation_oid:
                        raise SampleFailure()
                    real.append(row)
                clipped = len(real) > limit or plan.columns_truncated
                result = []
                for row in real[:limit]:
                    values = tuple(row[i] for i in range(2, 2 + len(plan.columns) * 2, 2))
                    if any(
                        value is not None and (not isinstance(value, str) or len(value) > 200)
                        for value in values
                    ):
                        raise SampleFailure("source_unreachable")
                    clipped = clipped or any(row[i] for i in range(3, 2 + len(plan.columns) * 2, 2))
                    result.append(values)
                return SampleResult(plan.columns, tuple(result), clipped)
    except SampleFailure:
        raise
    except asyncpg.exceptions.DivisionByZeroError:
        raise SampleFailure() from None
    except Exception:
        raise SampleFailure("source_unreachable") from None
    finally:
        if conn is not None:
            await postgres._close_confirmed(conn)


async def _record(
    tx: Tx,
    p: Principal,
    source: UUID,
    obj: UUID,
    request_id: UUID,
    when: datetime,
    elapsed: int,
    plan: SamplePlan | None,
    result: SampleResult | None,
    code: str = "",
) -> None:
    # No raw SQL, source column names, result values or submitted credentials.
    payload = json.dumps(
        [
            {
                "id": str(obj),
                "name": "source_object",
                "resource_type": "source_object",
                "source_id": str(source),
            }
        ]
    )
    await tx.execute(
        """INSERT INTO df.access_log(tenant_id,principal_kind,principal_id,principal_name,
        request_id,occurred_at,duration_ms,channel,origin,status,error_code,datasets,
        rows_returned,bytes_returned,truncated,authz_version,policy_version)
        VALUES($1,'member',$2,$3,$4,$5,$6,'web','preview',$7,$8,$9::jsonb,$10,$11,$12,$13,$14)""",
        p.tenant_id,
        str(p.user_id),
        p.name,
        request_id,
        when,
        elapsed,
        "ok" if not code else ("denied" if code == "source_object_not_found" else "error"),
        code,
        payload,
        len(result.rows) if result is not None else 0,
        len(json.dumps(result.rows, ensure_ascii=False).encode()) if result is not None else 0,
        result.truncated if result is not None else False,
        plan.authz_version if plan is not None else None,
        plan.policy_version if plan is not None else None,
    )


async def sample_object(
    db: Database,
    settings: Settings,
    admission: SampleAdmission,
    p: Principal,
    source: UUID,
    obj: UUID,
    request_id: UUID,
    limit: int,
) -> SampleResult:
    start, when = time.monotonic(), SYSTEM_CLOCK.now()
    plan = None
    try:
        if type(limit) is not int or not 1 <= limit <= 20:
            raise SampleFailure()
        async with db.in_tenant(p.tenant_id) as tx:
            plan = await _plan(tx, p, source, obj, settings)
        admission.acquire(p, plan)
        releasable = True
        try:
            async with SOURCE_SLOTS.hold(p.tenant_id, source, plan.concurrency):
                async with db.in_tenant(p.tenant_id) as tx:
                    if await _plan(tx, p, source, obj, settings) != plan:
                        raise SampleFailure()
                    epoch = await read_credential_epoch(
                        tx, settings.master_key, settings.master_key_previous
                    )
                    password = await load_password(
                        tx,
                        p.tenant_id,
                        source,
                        plan.credential_version,
                        settings.master_key,
                        previous=settings.master_key_previous,
                    )
                    if (
                        await read_credential_epoch(
                            tx, settings.master_key, settings.master_key_previous
                        )
                        != epoch
                    ):
                        raise SampleFailure()
                result = await _remote_sample(plan, password, limit)
        except SourceBusy:
            raise SampleFailure("source_busy") from None
        except SourceCloseUnconfirmed:
            releasable = False
            raise SampleFailure("source_unreachable") from None
        finally:
            if releasable:
                admission.release(p, plan)
        async with db.in_tenant(p.tenant_id) as tx:
            if (
                await _plan(tx, p, source, obj, settings) != plan
                or await read_credential_epoch(
                    tx, settings.master_key, settings.master_key_previous
                )
                != epoch
            ):
                raise SampleFailure()
            await _record(
                tx,
                p,
                source,
                obj,
                request_id,
                when,
                int((time.monotonic() - start) * 1000),
                plan,
                result,
            )
        return result
    except (SampleFailure, SourceConflict, PolicyError, DecryptError) as exc:
        code = exc.code if isinstance(exc, SampleFailure) else "source_object_not_found"
        try:
            async with db.in_tenant(p.tenant_id) as tx:
                await _record(
                    tx,
                    p,
                    source,
                    obj,
                    request_id,
                    when,
                    int((time.monotonic() - start) * 1000),
                    plan,
                    None,
                    code,
                )
        except Exception:
            raise SampleFailure("audit_unavailable") from None
        raise SampleFailure(code) from None
    except Exception:
        # A success cannot escape if final authorization or audit commit fails.
        raise SampleFailure("audit_unavailable") from None
