"""Same-turn result reference expansion, from visible logical SQL only."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlglot import exp

from datafoundation.store import Tx

from .rewrite import GatewayError, _parse_single

_CODE = re.compile(r"^r([1-9]|1[0-9]|20)$")


async def expand_results(
    tx: Tx,
    sql: str,
    tenant: UUID,
    user: UUID,
    turn: UUID | None,
    channel: str,
) -> tuple[str, tuple[str, ...]]:
    """The authenticated agent entry supplies trusted user and turn IDs.

    The expanded logical SQL re-enters the ordinary gateway parser and authorization.
    No cached result rows, physical SQL, expired or other-turn results are used.
    """
    if channel == "agent" and isinstance(sql, str) and len(sql) > 20_000:
        raise GatewayError("input_too_large", "SQL too long")
    root = _parse_single(sql)
    seen: set[str] = set()
    ctes: dict[str, exp.CTE] = {}
    depths: dict[str, int] = {}

    async def resolve(code: str, stack: tuple[str, ...]) -> int:
        if code in stack or len(stack) >= 5:
            raise GatewayError("too_complex", "result expansion depth")
        if code in depths:
            if len(stack) + depths[code] > 5:
                raise GatewayError("too_complex", "result expansion depth")
            return depths[code]
        seen.add(code)
        if len(seen) > 20:
            raise GatewayError("too_complex", "result expansion count")
        logical = await tx.fetchval(
            """SELECT logical_sql FROM df.agent_results
            WHERE tenant_id=$1 AND user_id=$2 AND turn_id=$3 AND code=$4
            AND expires_at>clock_timestamp()""",
            tenant,
            user,
            turn,
            code,
        )
        if not isinstance(logical, str):
            raise GatewayError("dataset_not_found", "数据集不存在")
        if len(logical) > 20_000:
            raise GatewayError("too_complex", "stored result expansion length")
        child = _parse_single(logical)
        child_depth = await expand(child, (*stack, code))
        depths[code] = child_depth + 1
        ctes[code] = exp.CTE(
            this=child,
            alias=exp.TableAlias(this=exp.to_identifier(f"__df_result_{code}", quoted=True)),
        )
        return depths[code]

    async def expand(tree: exp.Expression, stack: tuple[str, ...]) -> int:
        height = 0
        for table in list(tree.find_all(exp.Table)):
            if table.db.lower() != "result" or table.catalog:
                continue
            code = table.name.lower()
            if channel != "agent" or turn is None or not _CODE.fullmatch(code):
                raise GatewayError("dataset_not_found", "数据集不存在")
            height = max(height, await resolve(code, stack))
            alias = table.args.get("alias") or exp.TableAlias(this=exp.to_identifier(code))
            table.replace(
                exp.Table(
                    this=exp.to_identifier(f"__df_result_{code}", quoted=True),
                    alias=alias.copy(),
                )
            )
        for col in tree.find_all(exp.Column):
            if col.db.lower() == "result" and col.table.lower() in seen:
                col.set("db", None)
        return height

    await expand(root, ())
    if not seen:
        return sql, ()
    # Dependencies are inserted once in postorder (earlier result before its
    # consumer), separate from user CTE scopes. Every original and stored
    # statement was parsed with reserved identifiers forbidden above.
    current = root.args.get("with_")
    if isinstance(current, exp.With):
        current.set("expressions", [*ctes.values(), *current.expressions])
    else:
        root.set("with_", exp.With(expressions=list(ctes.values())))
    expanded = root.sql(dialect="duckdb", identify=True, comments=False)
    if len(expanded) > 100_000:
        raise GatewayError("too_complex", "result expansion length")
    return expanded, tuple(sorted(seen))


async def register_result(
    tx: Tx,
    tenant: UUID,
    user: UUID,
    turn: UUID,
    logical_sql: str,
    columns: Sequence[dict[str, Any]],
    source_datasets: Sequence[dict[str, str | None]],
) -> str | None:
    """Allocate at most 20 same-turn codes atomically in the access-audit tx.

    Persist only the original logical statement and metadata, never result
    rows, physical SQL/paths, credentials or an engine/display LIMIT.
    """
    if not all(isinstance(value, UUID) for value in (tenant, user, turn)):
        raise GatewayError("unauthorized", "invalid result identity")
    if not isinstance(logical_sql, str) or not 1 <= len(logical_sql) <= 20_000:
        raise GatewayError("input_too_large", "SQL too long")
    await tx.fetchval(
        "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
        f"agent_result:{tenant}:{user}:{turn}",
    )
    digest = hashlib.sha256(f"df.agent_result:v1:{tenant}:{user}:{turn}".encode()).digest()
    highest = await tx.fetchval(
        """SELECT highest_code FROM df.agent_result_watermarks
        WHERE tenant_id=$1 AND turn_digest=$2""",
        tenant,
        digest,
    )
    if highest is None:
        highest = 0
    if highest >= 20:
        return None
    code = f"r{highest + 1}"
    # The database trigger advances the durable watermark in this same
    # transaction. Expiry/cleanup cannot make a prior code available again.
    await tx.execute(
        """WITH n AS (SELECT clock_timestamp() AS t)
        INSERT INTO df.agent_results(tenant_id,user_id,turn_id,code,tool,logical_sql,
          columns,source_datasets,created_at,expires_at)
        SELECT $1,$2,$3,$4,'sql_query',$5,$6::jsonb,$7::jsonb,t,t+interval '30 minutes' FROM n""",
        tenant,
        user,
        turn,
        code,
        logical_sql,
        json.dumps([{"name": c["name"], "type": c["type"]} for c in columns]),
        json.dumps(list(source_datasets)),
    )
    return code


async def result_snapshots_changed(
    tx: Tx,
    tenant: UUID,
    user: UUID,
    turn: UUID,
    refs: tuple[str, ...],
    current_versions: dict[str, str | None],
) -> bool:
    """Compare previous logical-result versions, not data or authorization.

    Only existing same-turn references may be examined. Direct sources without
    snapshot IDs don't produce a version warning; the current policy and source
    are still re-evaluated by the gateway regardless of this advisory flag.
    """
    if not refs:
        return False
    rows = await tx.fetch(
        """SELECT code,source_datasets::text FROM df.agent_results
        WHERE tenant_id=$1 AND user_id=$2 AND turn_id=$3 AND code=ANY($4::text[])
        AND expires_at>clock_timestamp()""",
        tenant,
        user,
        turn,
        list(refs),
    )
    if {r["code"] for r in rows} != set(refs):
        raise GatewayError("dataset_not_found", "数据集不存在")
    for row in rows:
        try:
            datasets = json.loads(row["source_datasets"])
            if not isinstance(datasets, list):
                raise ValueError
            for item in datasets:
                if not isinstance(item, dict):
                    raise ValueError
                dataset_id, version = item["dataset_id"], item["snapshot_id"]
                if not isinstance(dataset_id, str) or (
                    version is not None and not isinstance(version, str)
                ):
                    raise ValueError
                if version is not None and current_versions.get(dataset_id) != version:
                    return True
        except (KeyError, TypeError, ValueError):
            # Older malformed metadata is never treated as proof of unchanged
            # source data; the logical SQL itself is independently authorized.
            return True
    return False
