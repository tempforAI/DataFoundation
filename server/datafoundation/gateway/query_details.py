"""Shared access-audit details derived only from current policy and rewritten SQL."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlglot import exp

from datafoundation.policy.decision import ColumnRule, VisibleSet, decide
from datafoundation.policy.repository import Snapshot

from .rewrite import CatalogEntry, Rewritten


def _details(
    plan: Rewritten,
    catalog: dict[str, CatalogEntry],
    snapshot: Snapshot,
    now: datetime,
    visible_sets: Mapping[tuple[str, str], VisibleSet] | None = None,
    *,
    purpose: str = "query",
) -> tuple[
    tuple[dict[str, str], ...],
    tuple[dict[str, str], ...],
    tuple[str, ...],
    tuple[dict[str, str], ...],
    dict[str, Any],
]:
    datasets = []
    columns = [
        {"dataset": dataset, "column": column, "rule": rule}
        for dataset, column, rule in plan.referenced_columns
    ]
    grants: set[str] = set()
    filters = []
    applied = []
    for key in plan.datasets:
        ds = catalog[key].dataset
        d = decide(snapshot.principal, ds, purpose, snapshot.grants, now, visible_sets=visible_sets)
        datasets.append({"id": str(ds.id), "name": key})
        grants.update(str(g) for g in d.grants)
        masked = []
        for c in ds.columns:
            rule = d.cols.get(c.id, ColumnRule.HIDDEN)
            if rule == ColumnRule.HIDDEN:
                continue
            if rule == ColumnRule.MASK:
                masked.append(c.name)
        row_filtered = not (isinstance(d.rows, exp.Boolean) and d.rows.this is True)
        if row_filtered:
            filters.append({"dataset": key, "text": "authorized predicate"})
        applied.append({"name": key, "row_filtered": row_filtered, "masked_columns": masked})
    filtered = any(d["row_filtered"] or d["masked_columns"] for d in applied)
    return (
        tuple(datasets),
        tuple(columns),
        tuple(sorted(grants)),
        tuple(filters),
        {
            "filtered": bool(filtered),
            "summary": "已按权限过滤数据" if filtered else "",
            "datasets": applied,
        },
    )
