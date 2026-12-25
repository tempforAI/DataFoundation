"""Pinned native PostgreSQL write adapter; rollback-only preview, checked commit.

The SQL plan is supplied only by the internal action grammar. No DSN or raw
request SQL is accepted here. Real use requires the calling action authorization.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4

import asyncpg
from sqlglot import exp

from datafoundation.actions.params import ActionFailure
from datafoundation.actions.sql import Plan, bind_postgres, preview_select
from datafoundation.config import Secret

from .egress import EgressDenied, EgressPolicy, pin_target
from .native_identity import BoundIdentity, RelationIdentity, read_database_identity
from .postgres import ProbeFailure, _close_confirmed, _deny_internal_database, _ensure_closed, _tls
from .source import PostgresConfig
from .source_slots import SourceCloseUnconfirmed, SourceLease

# Built-in scalar types with ordinary driver bind/compare semantics; no domain,
# enum, custom input/output or operator implementation is accepted.
_SCALARS = frozenset(
    {
        "bool",
        "int2",
        "int4",
        "int8",
        "float4",
        "float8",
        "numeric",
        "text",
        "varchar",
        "bpchar",
        "date",
        "time",
        "timetz",
        "timestamp",
        "timestamptz",
        "uuid",
        "bytea",
        "json",
        "jsonb",
    }
)


@dataclass(frozen=True)
class NativeResult:
    status: str
    affected: int | None = None
    code: str = ""
    preview_rows: tuple[dict[str, Any], ...] = ()


async def _connect(
    config: PostgresConfig,
    password: Secret,
    policy: EgressPolicy,
    timeout: int,
    authorize: Callable[[], Awaitable[None]] | None = None,
) -> Any:
    target = await pin_target(policy, config.host, config.port)
    if policy.mode == "saas" and config.sslmode in ("disable", "allow", "prefer"):
        raise ProbeFailure("tls_failed")
    ssl = _tls(config, target.host, str(target.ip))
    if authorize is not None:
        await authorize()
    return await asyncpg.connect(
        host=str(target.ip),
        port=target.port,
        database=config.database,
        user=config.username,
        password=password.reveal(),
        ssl=ssl,
        timeout=config.connect_timeout_seconds,
        command_timeout=timeout,
        server_settings={
            "search_path": "pg_catalog",
            "statement_timeout": str(timeout * 1000),
            "lock_timeout": "5000",
        },
    )


async def _check_shape(conn: Any, plan: Plan, expected_identity: BoundIdentity) -> None:
    shape = plan.shape
    row = await conn.fetchrow(
        """SELECT c.oid::bigint AS oid,c.relkind::text,
            EXISTS(SELECT 1 FROM pg_trigger tr WHERE tr.tgrelid=c.oid
            AND NOT tr.tgisinternal AND tr.tgenabled<>'D') AS has_triggers,
            EXISTS(SELECT 1 FROM pg_inherits i
            WHERE i.inhparent=c.oid OR i.inhrelid=c.oid) AS has_inheritance,
            EXISTS(SELECT 1 FROM pg_rewrite r WHERE r.ev_class=c.oid
            AND r.ev_enabled<>'D' AND (r.rulename<>'_RETURN' OR r.ev_type<>'1')) AS has_rules,
            EXISTS(SELECT 1 FROM pg_constraint f WHERE f.contype='f'
            AND f.confrelid=c.oid AND (f.confupdtype IN ('c','n','d')
            OR f.confdeltype IN ('c','n','d'))) AS has_cascade,
            (tam.amname='heap' AND tam.oid<16384) AS ordinary_heap,
            (c.relrowsecurity OR c.relforcerowsecurity OR EXISTS(
                SELECT 1 FROM pg_policy p WHERE p.polrelid=c.oid)) AS has_row_policy,
            EXISTS(SELECT 1 FROM pg_constraint x WHERE x.conrelid=c.oid
                AND x.contype IN ('c','x')) AS has_expression_constraint,
            EXISTS(SELECT 1 FROM pg_index i JOIN pg_class ic ON ic.oid=i.indexrelid
                JOIN pg_am iam ON iam.oid=ic.relam WHERE i.indrelid=c.oid
                AND (i.indexprs IS NOT NULL OR i.indpred IS NOT NULL
                  OR iam.amname NOT IN ('btree','hash') OR iam.oid>=16384
                  OR EXISTS(SELECT 1 FROM unnest(i.indclass) AS op(oid)
                    LEFT JOIN pg_opclass oc ON oc.oid=op.oid
                    LEFT JOIN pg_namespace onsp ON onsp.oid=oc.opcnamespace
                    WHERE oc.oid IS NULL OR oc.oid>=16384 OR oc.opcfamily>=16384
                      OR onsp.nspname<>'pg_catalog'))) AS has_unsafe_index,
            EXISTS(SELECT 1 FROM pg_constraint f
                CROSS JOIN LATERAL unnest(f.conpfeqop || f.conppeqop || f.conffeqop) AS op(oid)
                LEFT JOIN pg_operator o ON o.oid=op.oid
                LEFT JOIN pg_namespace onsp ON onsp.oid=o.oprnamespace
                LEFT JOIN pg_proc p ON p.oid=o.oprcode
                LEFT JOIN pg_namespace pnsp ON pnsp.oid=p.pronamespace
                WHERE f.contype='f' AND (f.conrelid=c.oid OR f.confrelid=c.oid)
                  AND (o.oid IS NULL OR o.oid>=16384 OR onsp.nspname<>'pg_catalog'
                    OR p.oid IS NULL OR p.oid>=16384 OR pnsp.nspname<>'pg_catalog'))
                AS has_unsafe_fk
           FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           LEFT JOIN pg_am tam ON tam.oid=c.relam
           WHERE n.nspname=$1 AND c.relname=$2""",
        shape.schema,
        shape.name,
    )
    if (
        row is None
        or row["relkind"] != "r"
        or row["has_triggers"]
        or row["has_inheritance"]
        or row["has_rules"]
        or row["has_cascade"]
        or not row["ordinary_heap"]
        or row["has_row_policy"]
        or row["has_expression_constraint"]
        or row["has_unsafe_index"]
        or row["has_unsafe_fk"]
    ):
        # An ordinary inheritance parent can otherwise update descendant
        # relations outside the declared identity; reject both directions.
        # Trigger external effects cannot be rolled back. Rules and cascading
        # referential actions can modify relations beyond the authorized target.
        raise ActionFailure("action_sql_forbidden")
    identity = RelationIdentity.parse(await read_database_identity(conn), row["oid"])
    if identity is None or identity.bind(expected_identity.config_version) != expected_identity:
        raise ActionFailure("action_changed")
    fields = await conn.fetch(
        """SELECT a.attname,a.atthasdef,a.attidentity::text,a.attgenerated::text,
            t.oid::bigint AS type_oid,t.typname,t.typtype::text,n.nspname AS type_schema
            FROM pg_attribute a JOIN pg_type t ON t.oid=a.atttypid
            JOIN pg_namespace n ON n.oid=t.typnamespace
            WHERE a.attrelid=$1 AND a.attnum>0 AND NOT a.attisdropped""",
        row["oid"],
    )
    for field in fields:
        if (
            field["type_schema"] != "pg_catalog"
            or field["type_oid"] >= 16384
            or field["typtype"] != "b"
            or field["typname"] not in _SCALARS
            or field["attgenerated"] != ""
            or field["attidentity"] not in ("", "a", "d")
            or (
                plan.kind == "insert"
                and (
                    field["attidentity"] == "a"
                    or (
                        field["attname"] not in plan.changed
                        and (field["atthasdef"] or field["attidentity"] != "")
                    )
                )
            )
        ):
            # Reject anything that could evaluate a source-owned expression or
            # advance a sequence implicitly. Explicit scalar values and non-INSERT
            # actions never evaluate normal column defaults (the grammar forbids DEFAULT).
            raise ActionFailure("action_sql_forbidden")
    primary = await conn.fetch(
        """SELECT a.attname FROM pg_index i
           JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum,ord) ON true
           JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.attnum
           WHERE i.indrelid=$1 AND i.indisprimary ORDER BY k.ord""",
        row["oid"],
    )
    if shape.columns != {r["attname"] for r in fields} or shape.primary_key != tuple(
        r["attname"] for r in primary
    ):
        raise ActionFailure("action_sql_forbidden")


def _count(tag: str) -> int:
    match = re.fullmatch(r"(?:UPDATE|DELETE|INSERT 0) (\d+)", tag)
    if not match:
        raise ActionFailure("action_execution_failed")
    return int(match[1])


def _quote(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", name):
        raise ActionFailure("action_sql_forbidden")
    return '"' + name + '"'


async def _bind_temp_target(conn: Any, plan: Plan, identity: BoundIdentity) -> Plan:
    """Pin the executable relation by actual same-session view dependencies.

    The original table's lock does not lock its schema name. A concurrent
    schema rename could otherwise make fresh SQL resolve a replacement table.
    The generated view is simple, invoker-security and transaction/session
    local; its parsed rewrite rule must depend on exactly the original OID.
    """
    if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_event_trigger WHERE evtenabled<>'D')"):
        # Creating even a temp view is DDL: never execute unreviewed source
        # event triggers (which may have side effects outside the transaction).
        raise ActionFailure("action_sql_forbidden")
    shape = plan.shape
    name = "_df_action_" + uuid4().hex
    target = _quote(shape.schema) + "." + _quote(shape.name)
    projection = ", ".join(_quote(column) for column in sorted(shape.columns))
    view = _quote("pg_temp") + "." + _quote(name)
    try:
        await conn.execute(
            f"CREATE TEMP VIEW {view} WITH (security_invoker=true) AS "  # noqa:S608 -- generated, strictly quoted identifiers.
            f"SELECT {projection} FROM ONLY {target}"
        )
    except asyncpg.PostgresError:
        # Older versions or roles without TEMP / source privileges are not an
        # excuse to fall back to the unbound qualified relation name.
        raise ActionFailure("action_sql_forbidden") from None
    evidence = await conn.fetchrow(
        """SELECT v.oid::bigint AS oid,v.relkind::text,v.relpersistence::text,
            v.relowner=(SELECT oid FROM pg_roles WHERE rolname=current_user) AS same_owner,
            v.reloptions,
            (pg_relation_is_updatable(v.oid,false)&28)=28 AS updatable,
            (SELECT count(*) FROM pg_rewrite r WHERE r.ev_class=v.oid) AS rules,
            (SELECT count(*) FROM pg_rewrite r WHERE r.ev_class=v.oid
                AND r.rulename='_RETURN' AND r.ev_type='1' AND r.is_instead) AS returns,
            (SELECT count(*) FROM pg_trigger t WHERE t.tgrelid=v.oid) AS triggers,
            ARRAY(SELECT DISTINCT d.refobjid::bigint AS ref
                FROM pg_depend d JOIN pg_rewrite r ON r.oid=d.objid
                WHERE d.classid='pg_catalog.pg_rewrite'::regclass
                  AND d.refclassid='pg_catalog.pg_class'::regclass
                  AND r.ev_class=v.oid AND r.rulename='_RETURN' AND d.refobjid<>v.oid
                ORDER BY ref) AS dependencies,
            ARRAY(SELECT a.attname::text FROM pg_attribute a
                WHERE a.attrelid=v.oid AND a.attnum>0 AND NOT a.attisdropped
                ORDER BY a.attnum) AS columns
        FROM pg_class v WHERE v.relnamespace=pg_my_temp_schema()
          AND pg_my_temp_schema()<>0 AND v.relname=$1""",
        name,
    )
    if (
        evidence is None
        or evidence["relkind"] != "v"
        or evidence["relpersistence"] != "t"
        or evidence["same_owner"] is not True
        or evidence["reloptions"] != ["security_invoker=true"]
        or evidence["updatable"] is not True
        or evidence["rules"] != 1
        or evidence["returns"] != 1
        or evidence["triggers"] != 0
        or evidence["dependencies"] != [identity.relation.relation_oid]
        or frozenset(evidence["columns"]) != shape.columns
    ):
        # The candidate may have resolved a replacement name during CREATE;
        # do not execute either its DML or even its preview SELECT.
        raise ActionFailure("action_changed")

    statement = plan.statement.copy()
    table = statement.this
    if isinstance(table, exp.Schema):
        table = table.this
    if (
        not isinstance(table, exp.Table)
        or table.db != shape.schema
        or table.name != shape.name
        or table.catalog
    ):
        raise ActionFailure("action_sql_forbidden")
    table.set("this", exp.to_identifier(name, quoted=True))
    table.set("db", exp.to_identifier("pg_temp", quoted=True))
    return replace(plan, statement=statement, shape=replace(shape, schema="pg_temp", name=name))


async def _after(conn: Any, plan: Plan, before: list[Any]) -> list[Any]:
    if not before:
        return []
    keys = plan.shape.primary_key
    columns = tuple(dict.fromkeys((*keys, *plan.changed)))
    args = []
    clauses = []
    for row in before[:20]:
        terms = []
        for key in keys:
            args.append(row[key])
            terms.append(f"{_quote(key)} = ${len(args)}")
        clauses.append("(" + " AND ".join(terms) + ")")
    table = _quote(plan.shape.schema) + "." + _quote(plan.shape.name)
    fields = ", ".join(map(_quote, columns))
    condition = " OR ".join(clauses)
    # All identifiers validated from live metadata, placeholders generated from
    # list indices, and actual record values are separate driver arguments.
    return list(await conn.fetch(f"SELECT {fields} FROM {table} WHERE {condition}", *args))  # noqa: S608 -- identifiers and placeholders validated/generated.


def _preview_rows(plan: Plan, before: list[Any], after: list[Any]) -> tuple[dict[str, Any], ...]:
    after_by = {tuple(row[k] for k in plan.shape.primary_key): row for row in after}
    values = []
    for row in before[:20]:
        result = {k: row[k] for k in plan.shape.primary_key}
        if plan.kind == "update":
            new = after_by.get(tuple(row[k] for k in plan.shape.primary_key))
            for col in plan.changed:
                result[col] = {"before": row[col], "after": new[col] if new is not None else None}
        values.append(result)
    return tuple(values)


async def execute_postgres_action(
    config: PostgresConfig,
    password: Secret,
    policy: EgressPolicy,
    plan: Plan,
    params: dict[str, Any],
    *,
    preview: bool,
    expected: int | None,
    max_rows: int,
    timeout: int = 10,
    expected_identity: BoundIdentity,
    source_lease: SourceLease | None = None,
    authorize: Callable[[], Awaitable[None]] | None = None,
) -> NativeResult:
    # Production supplies the lease from the authorized source snapshot;
    # direct adapter tests exercise the native contract independently.
    con: Any | None = None
    try:
        if (
            not isinstance(expected_identity, BoundIdentity)
            or not 1 <= max_rows <= 1000
            or not 1 <= timeout <= 30
            or (not preview and (expected is None or not 1 <= expected <= max_rows))
        ):
            raise ActionFailure("action_sql_forbidden")
        try:
            con = await _connect(config, password, policy, timeout, authorize)
        except (EgressDenied, ProbeFailure, asyncpg.PostgresError, OSError, TimeoutError):
            return NativeResult("failed", code="action_execution_failed")
    finally:
        # asyncpg owns cleanup until its connection constructor returns a handle.
        if con is None and source_lease is not None:
            source_lease.release()

    result: NativeResult | None = None
    try:
        result = await _execute_connected(
            con,
            plan,
            params,
            preview=preview,
            expected=expected,
            max_rows=max_rows,
            timeout=timeout,
            expected_identity=expected_identity,
            authorize=authorize,
        )
    finally:
        try:
            await _close_confirmed(con)
        except SourceCloseUnconfirmed:
            # Never refund a slot while the source connection may still live.
            # If commit/rollback already returned, preserve that real outcome.
            if result is None:
                raise
        except asyncio.CancelledError:
            # _close_confirmed propagates cancellation only after actual close
            # is confirmed. Do not hide a definitely committed write.
            if source_lease is not None:
                source_lease.release()
            if result is None or preview or result.status != "succeeded":
                raise
        except Exception:
            # A driver cleanup error other than cancellation is independent
            # of an already confirmed transaction result.
            try:
                _ensure_closed(con)
            except SourceCloseUnconfirmed:
                if result is None:
                    raise
            else:
                if source_lease is not None:
                    source_lease.release()
            if result is None:
                raise
        else:
            if source_lease is not None:
                source_lease.release()
    if result is None:
        return NativeResult("unknown", code="action_outcome_unknown")
    return result


async def _execute_connected(
    con: Any,
    plan: Plan,
    params: dict[str, Any],
    *,
    preview: bool,
    expected: int | None,
    max_rows: int,
    timeout: int,
    expected_identity: BoundIdentity,
    authorize: Callable[[], Awaitable[None]] | None = None,
) -> NativeResult:
    tx = None
    committing = False
    try:
        await _deny_internal_database(con)
        tx = con.transaction()
        await tx.start()
        await con.execute("SET LOCAL lock_timeout='5s'")
        await con.execute("SELECT set_config('statement_timeout',$1,true)", f"{timeout}s")
        table = _quote(plan.shape.schema) + "." + _quote(plan.shape.name)
        # Block inheritance and trigger DDL (including SHARE UPDATE EXCLUSIVE)
        # before reading the actual physical identity and table constraints.
        await con.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
        await _check_shape(con, plan, expected_identity)
        plan = await _bind_temp_target(con, plan, expected_identity)
        before = []
        if preview and plan.kind in ("update", "delete"):
            query, values = preview_select(plan, params)
            before = list(await con.fetch(query, *values))
        statement, values = bind_postgres(plan.statement, params)
        if authorize is not None:
            await authorize()
        tag = await con.execute(statement, *values)
        count = _count(tag)
        if preview:
            if count == 0:
                await tx.rollback()
                tx = None
                return NativeResult("failed", code="action_no_rows_matched")
            if count > max_rows:
                await tx.rollback()
                tx = None
                return NativeResult("failed", code="action_too_many_rows")
            after = await _after(con, plan, before) if plan.kind == "update" else []
            rows = _preview_rows(plan, before, after)
            await tx.rollback()
            tx = None
            return NativeResult("succeeded", count, preview_rows=rows)
        if count != expected or count > max_rows:
            await tx.rollback()
            tx = None
            return NativeResult("failed", code="action_preview_stale")
        # No side effect is committed after a failed current-epoch check.
        # After COMMIT succeeds, cleanup/rotation cannot turn it into failure.
        if authorize is not None:
            await authorize()
        committing = True
        await tx.commit()
        tx = None
        committing = False
        return NativeResult("succeeded", count)
    except ActionFailure as exc:
        return NativeResult("failed", code=exc.code)
    except (asyncpg.PostgresError, OSError, TimeoutError, ProbeFailure):
        return NativeResult(
            "unknown" if committing else "failed",
            code="action_outcome_unknown" if committing else "action_execution_failed",
        )
    finally:
        if tx is not None and not committing:
            try:
                await tx.rollback()
            except Exception:
                con.terminate()
