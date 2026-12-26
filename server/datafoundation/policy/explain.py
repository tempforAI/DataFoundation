"""Authenticated policy inspection and visibility DI (07 §13)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from uuid import UUID

from datafoundation.policy.decision import (
    ColumnRule,
    DatasetSpec,
    Decision,
    PolicyError,
    VisibleSet,
    _covers,
    closure,
    decide,
    subject_matches,
)
from datafoundation.policy.repository import Snapshot

VisibilityProvider = Callable[
    [UUID, UUID, int, str, str],
    Awaitable[tuple[bool, tuple[tuple[str, ...], ...], frozenset[str]]],
]


def dataset_for(snapshot: Snapshot, ref: str) -> DatasetSpec:
    found = [x for x in snapshot.datasets if ref in {str(x.id), f"{x.space}.{x.name}"}]
    if len(found) != 1:
        raise PolicyError("dataset_not_found")
    return found[0]


def inherit_requirements(node: object) -> set[tuple[str, str]]:
    result: set[tuple[str, str]] = set()
    todo = [node]
    while todo:
        node = todo.pop()
        if isinstance(node, dict):
            raw = node.get("inherit_object")
            if isinstance(raw, dict):
                obj, match = raw.get("object"), raw.get("match")
                if isinstance(obj, str) and isinstance(match, str):
                    result.add((obj, match))
            todo.extend(node.values())
        elif isinstance(node, list):
            todo.extend(node)
    return result


async def decide_with_visibility(
    snapshot: Snapshot,
    ds: DatasetSpec,
    action: str,
    now: datetime,
    provider: VisibilityProvider | None,
    memo: dict[tuple[str, str], VisibleSet] | None = None,
) -> Decision:
    p = snapshot.principal
    requirements: set[tuple[str, str]] = set()
    if p.account_role != "owner":
        for g in snapshot.grants:
            if (
                subject_matches(g, p)
                and _covers(g, ds)
                and action in closure(g.actions)
                and (g.channels is None or p.channel in g.channels)
                and (g.valid_from is None or g.valid_from <= now)
                and (g.valid_until is None or now < g.valid_until)
            ):
                requirements.update(inherit_requirements(g.row_filter))
    sets = memo if memo is not None else {}
    if requirements:
        if provider is None or p.user_id is None:
            raise PolicyError("zens_unavailable")
        try:
            async with asyncio.timeout(5):
                for obj, match in sorted(requirements):
                    if (obj, match) not in sets:
                        unrestricted, rows, hidden = await provider(
                            p.tenant_id, p.user_id, p.authz_version, obj, match
                        )
                        sets[obj, match] = VisibleSet(unrestricted, rows, hidden)
        except Exception as exc:
            # No remote error or identifying value is exposed to callers.
            code = (
                "inherit_set_too_large"
                if getattr(exc, "code", None) == "inherit_set_too_large"
                else "zens_unavailable"
            )
            raise PolicyError(code) from exc
    return decide(p, ds, action, snapshot.grants, now, visible_sets=sets)


def visible_columns(ds: DatasetSpec, decision: Decision) -> list[dict[str, object]]:
    return [
        {"name": c.name, "rule": decision.cols[c.id].name.lower()}
        for c in ds.columns
        if not c.is_system and decision.cols.get(c.id, ColumnRule.HIDDEN) != ColumnRule.HIDDEN
    ]


def explain_result(
    snap: Snapshot,
    ds: DatasetSpec,
    decision: Decision,
    *,
    privileged: bool,
) -> Mapping[str, object]:
    visible = visible_columns(ds, decision)
    unrestricted = decision.rows.sql(dialect="duckdb").upper() == "TRUE"
    if not privileged:
        return {"rows_text": "不限行" if unrestricted else "按授权范围过滤", "columns": visible}
    p = snap.principal
    # Do not expose temporary visibility keys/identity values, even to inspectors.
    return {
        "allowed": decision.allowed,
        "steps": [
            {"check": "subject", "passed": True, "detail": p.kind},
            {
                "check": "versions",
                "passed": True,
                "detail": f"authz={p.authz_version}; policy={p.policy_version}",
            },
            {
                "check": "grants",
                "passed": bool(decision.grants) or p.account_role == "owner",
                "grants": [{"id": str(g), "matched": True} for g in decision.grants],
            },
            {"check": "action", "passed": decision.allowed, "detail": decision.reason},
            {
                "check": "rows",
                "passed": decision.allowed,
                "detail": "不限行" if unrestricted else "按授权范围过滤",
                "sql": decision.rows.sql(dialect="duckdb"),
            },
            {
                "check": "inherit",
                "passed": True,
                "detail": "已按主程序判定" if decision.relations else "无临时可见集合",
            },
            {
                "check": "columns",
                "passed": bool(visible),
                "columns": [
                    {
                        "name": c.name,
                        "rule": decision.cols.get(c.id, ColumnRule.HIDDEN).name.lower(),
                    }
                    for c in ds.columns
                    if not c.removed and not c.is_system
                ],
            },
        ],
    }
