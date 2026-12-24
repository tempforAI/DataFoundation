"""Qualified logical AST output-mask lineage and conservative audit references.

This only describes already enforced masking. Unresolved/ambiguous lineage
falls back to masked when any input has masking; never relaxes policy.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope, traverse_scope

from datafoundation.policy.decision import ColumnRule


@dataclass(frozen=True)
class ResultLineage:
    output_masks: tuple[bool, ...]
    referenced: tuple[tuple[str, str, str], ...]


def describe_lineage(
    root: exp.Expression,
    exposed: Mapping[str, Mapping[str, ColumnRule]],
) -> ResultLineage:
    fallback = any(rule == ColumnRule.MASK for cols in exposed.values() for rule in cols.values())
    all_refs = tuple(
        sorted(
            (dataset, column, rule.name.lower())
            for dataset, cols in exposed.items()
            for column, rule in cols.items()
        )
    )
    root_selects = getattr(root, "selects", ())
    fallback_result = ResultLineage(tuple(fallback for _ in root_selects), all_refs)
    if len(root_selects) > 1024:
        return fallback_result
    try:
        scope = build_scope(root)
        if scope is None:
            return fallback_result
        seen: dict[tuple[int, int], bool] = {}
        exploring: set[tuple[int, int]] = set()

        def source_for(column: exp.Column, current: Scope) -> exp.Table | Scope | None:
            alias = column.table
            if not alias:
                return None
            check: Scope | None = current
            while check is not None:
                source = check.sources.get(alias)
                if isinstance(source, (exp.Table, Scope)):
                    return source
                check = check.parent
            return None

        def physical_column(
            table: exp.Table, column: exp.Column
        ) -> tuple[str, str, ColumnRule] | None:
            key = f"{table.db.lower()}.{table.name.lower()}"
            rule = exposed.get(key, {}).get(column.name.lower())
            if rule is None:
                return None
            return key, column.name.lower(), rule

        def projection(current: Scope, index: int, depth: int) -> bool:
            marker = (id(current), index)
            if depth > 64 or marker in exploring:
                return fallback
            if marker in seen:
                return seen[marker]
            selects = getattr(current.expression, "selects", ())
            if index >= len(selects):
                return fallback
            exploring.add(marker)
            if current.set_operation_scopes:
                mask = any(
                    projection(branch, index, depth + 1) for branch in current.set_operation_scopes
                )
            else:
                expression = selects[index]
                # Complex scalar subqueries use conservative fallback; direct
                # select/CTE/derived/set lineage is resolved precisely.
                if any(isinstance(node, (exp.Subquery, exp.Query)) for node in expression.walk()):
                    mask = fallback
                else:
                    mask = False
                    for col in expression.find_all(exp.Column):
                        if isinstance(col.this, exp.Star):
                            mask = mask or fallback
                            continue
                        source = source_for(col, current)
                        if isinstance(source, exp.Table):
                            resolved = physical_column(source, col)
                            mask = mask or (
                                fallback if resolved is None else resolved[2] == ColumnRule.MASK
                            )
                        elif isinstance(source, Scope):
                            choices = [
                                i
                                for i, s in enumerate(getattr(source.expression, "selects", ()))
                                if s.alias_or_name.lower() == col.name.lower()
                            ]
                            mask = mask or (
                                projection(source, choices[0], depth + 1)
                                if len(choices) == 1
                                else fallback
                            )
                        else:
                            mask = mask or fallback
            exploring.remove(marker)
            seen[marker] = mask
            return mask

        masks = tuple(projection(scope, index, 0) for index in range(len(root_selects)))
        refs: set[tuple[str, str, str]] = set()

        # Scope.columns can omit an unresolved qualified star; audit all
        # exposed inputs rather than under-reporting an incomplete shape.
        def known_order_alias(column: exp.Column) -> bool:
            ordered = column.parent
            order = ordered.parent if isinstance(ordered, exp.Ordered) else None
            owner = order.parent if isinstance(order, exp.Order) else None
            return (
                isinstance(owner, exp.Query)
                and sum(
                    select.alias_or_name.lower() == column.name.lower() for select in owner.selects
                )
                == 1
            )

        incomplete = any(
            isinstance(column.this, exp.Star)
            or (not column.table and not known_order_alias(column))
            for column in root.find_all(exp.Column)
        )
        for current in traverse_scope(root):
            for column in current.columns:
                source = source_for(column, current)
                if isinstance(source, exp.Table):
                    resolved = physical_column(source, column)
                    if resolved is None:
                        # A constant range table is not a logical dataset.
                        if not isinstance(source.this, exp.GenerateSeries):
                            incomplete = True
                    else:
                        refs.add((resolved[0], resolved[1], resolved[2].name.lower()))
                elif source is None and column.table:
                    incomplete = True
        return ResultLineage(masks, all_refs if incomplete else tuple(sorted(refs)))
    except Exception:
        return fallback_result
