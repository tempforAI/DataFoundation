"""Pinned native PostgreSQL write adapter; rollback-only preview, checked commit.

The SQL plan is supplied only by the internal action grammar. No DSN or raw
request SQL is accepted here. Real use requires the calling action authorization.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import asyncpg

from datafoundation.actions.params import ActionFailure
from datafoundation.actions.sql import Plan, bind_postgres, preview_select
from datafoundation.config import Secret

from .egress import EgressDenied, EgressPolicy, pin_target
from .postgres import ProbeFailure, _close, _deny_internal_database, _tls
from .source import PostgresConfig


@dataclass(frozen=True)
class NativeResult:
    status: str
    affected: int | None = None
    code: str = ""
    preview_rows: tuple[dict[str, Any], ...] = ()


async def _connect(
    config: PostgresConfig, password: Secret, policy: EgressPolicy, timeout: int
) -> Any:
    target = await pin_target(policy, config.host, config.port)
    if policy.mode == "saas" and config.sslmode in ("disable", "allow", "prefer"):
        raise ProbeFailure("tls_failed")
    ssl = _tls(config, target.host, str(target.ip))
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


async def _check_shape(conn: Any, plan: Plan) -> None:
    shape = plan.shape
    row = await conn.fetchrow(
        """SELECT c.oid,c.relkind::text,EXISTS(SELECT 1 FROM pg_trigger tr WHERE tr.tgrelid=c.oid
            AND NOT tr.tgisinternal AND tr.tgenabled<>'D') AS has_triggers
           FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname=$1 AND c.relname=$2""",
        shape.schema,
        shape.name,
    )
    if row is None or row["relkind"] != "r" or row["has_triggers"]:
        # Trigger external effects cannot be rolled back; conservative fail
        # closed until a separately approved trigger-warning workflow exists.
        raise ActionFailure("action_sql_forbidden")
    fields = await conn.fetch(
        "SELECT attname FROM pg_attribute WHERE attrelid=$1 AND attnum>0 AND NOT attisdropped",
        row["oid"],
    )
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
) -> NativeResult:
    if (
        not 1 <= max_rows <= 1000
        or not 1 <= timeout <= 30
        or (not preview and (expected is None or not 1 <= expected <= max_rows))
    ):
        raise ActionFailure("action_sql_forbidden")
    try:
        con = await _connect(config, password, policy, timeout)
    except (EgressDenied, ProbeFailure, asyncpg.PostgresError, OSError, TimeoutError):
        return NativeResult("failed", code="action_execution_failed")
    tx = None
    committing = False
    try:
        await _deny_internal_database(con)
        tx = con.transaction()
        await tx.start()
        await con.execute("SET LOCAL lock_timeout='5s'")
        await con.execute("SELECT set_config('statement_timeout',$1,true)", f"{timeout}s")
        table = _quote(plan.shape.schema) + "." + _quote(plan.shape.name)
        await con.execute(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE")
        await _check_shape(con, plan)
        before = []
        if preview and plan.kind in ("update", "delete"):
            query, values = preview_select(plan, params)
            before = list(await con.fetch(query, *values))
        statement, values = bind_postgres(plan.statement, params)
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
        await _close(con)
