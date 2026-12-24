"""Same-turn result reference expansion, from visible logical SQL only."""

from __future__ import annotations

import re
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
    root = _parse_single(sql)
    seen: set[str] = set()
    digest_count = 0

    async def expand(tree: exp.Expression, stack: tuple[str, ...]) -> None:
        nonlocal digest_count
        for table in list(tree.find_all(exp.Table)):
            if table.db.lower() != "result" or table.catalog:
                continue
            code = table.name.lower()
            if channel != "agent" or turn is None or not _CODE.fullmatch(code):
                raise GatewayError("dataset_not_found", "数据集不存在")
            if code in stack or len(stack) >= 5:
                raise GatewayError("too_complex", "result expansion depth")
            seen.add(code)
            digest_count += 1
            if len(seen) > 20 or digest_count > 20:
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
            child = _parse_single(logical)
            await expand(child, (*stack, code))
            alias = table.args.get("alias") or exp.TableAlias(this=exp.to_identifier(code))
            table.replace(exp.Subquery(this=child, alias=alias.copy()))
        # Fully qualified result column refs become local derived alias refs.
        for col in tree.find_all(exp.Column):
            if col.db.lower() == "result" and col.table.lower() in seen:
                col.set("db", None)

    await expand(root, ())
    if not seen:
        return sql, ()
    expanded = root.sql(dialect="duckdb", identify=True, comments=False)
    if len(expanded) > 100_000:
        raise GatewayError("too_complex", "result expansion length")
    return expanded, tuple(sorted(seen))
