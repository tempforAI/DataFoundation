"""Initial date-only single-source logical metric compiler.

Trusted checked document and actual current catalog/actor only. No joins,
ratio/derived/time offsets, restricted metric grants, or query execution.
Only a bounded AND of checked categorical string equalities and membership,
and absolute ranges on a checked secondary DATE column, is supported.
The existing gateway still applies real row/column policies.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import ValidationError
from sqlglot import exp

from datafoundation.gateway.rewrite import CatalogEntry, GatewayError, Rewritten, rewrite
from datafoundation.gateway.syntax import MAX_SQL_CHARS
from datafoundation.policy.decision import ColumnRule, Grant, PolicyError, PolicyPrincipal, decide
from datafoundation.semantic.simple_document import (
    CheckedSimpleDocument,
    DocInvalid,
    SimpleDocument,
    _metric_fingerprint,
)


@dataclass(frozen=True)
class SimpleEquality:
    left: str
    value: str = field(repr=False)


@dataclass(frozen=True)
class SimpleMembership:
    left: str
    values: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True)
class SimpleDateWindow:
    left: str
    start: date
    end: date


@dataclass(frozen=True)
class SimpleOrder:
    by: str
    dir: Literal["asc", "desc"]


@dataclass(frozen=True)
class SimpleQuery:
    metric: str
    dimensions: tuple[str, ...]
    start: date
    end: date
    max_rows: int = 1000
    order: tuple[SimpleOrder, ...] = ()
    where: tuple[SimpleEquality | SimpleMembership | SimpleDateWindow, ...] = field(
        default=(), repr=False
    )


@dataclass(frozen=True)
class CompiledSimple:
    logical_sql: str = field(repr=False)
    rewritten: Rewritten = field(repr=False)
    columns: tuple[str, ...]


def compile_simple(
    checked: CheckedSimpleDocument,
    query: SimpleQuery,
    *,
    catalog: Mapping[str, CatalogEntry],
    actor: PolicyPrincipal,
    grants: tuple[Grant, ...],
    now: datetime,
    grain: Literal["day", "month"] | None = None,
) -> CompiledSimple:
    if (
        type(checked) is not CheckedSimpleDocument
        or type(query) is not SimpleQuery
        or actor.kind != "member"
        or actor.user_id is None
        or now.utcoffset() is None
        or type(query.start) is not date
        or type(query.end) is not date
        or not 0 < (query.end - query.start).days <= 3660
        or type(query.dimensions) is not tuple
        or len(query.dimensions) > 20
        or any(not isinstance(d, str) for d in query.dimensions)
        or len(set(query.dimensions)) != len(query.dimensions)
        or type(query.order) is not tuple
        or len(query.order) > 3
        or any(
            type(item) is not SimpleOrder
            or type(item.by) is not str
            or type(item.dir) is not str
            or item.dir not in {"asc", "desc"}
            for item in query.order
        )
        or type(query.where) is not tuple
        or len(query.where) > 10
        or type(query.max_rows) is not int
        or not 1 <= query.max_rows <= (200 if actor.channel == "agent" else 10_000)
        or (grain is not None and (type(grain) is not str or grain not in {"day", "month"}))
    ):
        raise DocInvalid("metric_query_invalid")
    total_chars = 0
    try:
        for term in query.where:
            if type(term) is SimpleDateWindow:
                if (
                    type(term.left) is not str
                    or not 3 <= len(term.left) <= 129
                    or type(term.start) is not date
                    or type(term.end) is not date
                    or not 0 < (term.end - term.start).days <= 3660
                ):
                    raise DocInvalid("metric_query_invalid")
                total_chars += 20
                if total_chars > MAX_SQL_CHARS:
                    raise DocInvalid("metric_query_invalid")
                continue
            if type(term) is SimpleEquality:
                values: tuple[str, ...] = (term.value,)
            elif type(term) is SimpleMembership:
                values = term.values
            else:
                raise DocInvalid("metric_query_invalid")
            if (
                type(term.left) is not str
                or not 3 <= len(term.left) <= 129
                or type(values) is not tuple
                or not 1 <= len(values) <= 1000
            ):
                raise DocInvalid("metric_query_invalid")
            for filter_value in values:
                if (
                    type(filter_value) is not str
                    or not 1 <= len(filter_value) <= 1000
                    or "\x00" in filter_value
                ):
                    raise DocInvalid("metric_query_invalid")
                filter_value.encode("utf-8")
                total_chars += len(filter_value)
                if total_chars > MAX_SQL_CHARS:
                    raise DocInvalid("metric_query_invalid")
    except UnicodeError:
        raise DocInvalid("metric_query_invalid") from None
    try:
        doc = SimpleDocument.model_validate_json(checked.canonical_json)
    except ValidationError:
        raise DocInvalid("unknown_metric") from None
    candidates = [m for m in doc.metrics if m.key == query.metric]
    bindings = [b for b in checked.bindings if b.key == query.metric]
    if len(candidates) != 1 or len(bindings) != 1 or candidates[0].access != "inherit":
        raise DocInvalid("unknown_metric")
    metric, binding = candidates[0], bindings[0]
    model_key, sep, measure_key = metric.type_params.measure.partition(".")
    models = [m for m in doc.semantic_models if m.key == model_key]
    if (
        not sep
        or len(models) != 1
        or (model_key, measure_key) != (binding.model_key, binding.measure_key)
    ):
        raise DocInvalid("unknown_metric")
    model = models[0]
    entry = catalog.get(model.dataset)
    if (
        entry is None
        or entry.dataset.tenant_id != actor.tenant_id
        or entry.dataset.id != binding.dataset_id
        or entry.dataset.kind not in {"lake", "federated"}
        or model.dataset != f"{entry.dataset.space}.{entry.dataset.name}"
    ):
        raise DocInvalid("unknown_metric")
    measures = [m for m in model.measures if m.key == measure_key]
    dims = {d.key: d for d in model.dimensions}
    if len(measures) != 1 or len(dims) != len(model.dimensions):
        raise DocInvalid("unknown_metric")
    measure = measures[0]
    time = measure.time or model.default_time
    if time is None or time not in dims or dims[time].type != "time":
        raise DocInvalid("unknown_metric")
    allowed = (
        [f"{model_key}.{d.key}" for d in dims.values() if not d.hidden]
        if metric.dimensions == "auto"
        else list(metric.dimensions)
    )
    if any(ref not in allowed for ref in query.dimensions):
        raise DocInvalid("unknown_dimension")
    if any(term.left not in allowed for term in query.where):
        raise DocInvalid("unknown_dimension")
    if any(ref.split(".")[0] != model_key or ref.split(".")[-1] not in dims for ref in allowed):
        raise DocInvalid("unknown_metric")
    try:
        policy = decide(actor, entry.dataset, "query", grants, now)
    except PolicyError:
        raise DocInvalid("unknown_metric") from None
    if not policy.allowed:
        raise DocInvalid("unknown_metric")
    cols = {
        c.name: c
        for c in entry.dataset.columns
        if not c.removed
        and not c.name.startswith("_df_")
        and c.sensitivity in {"public", "internal"}
        and c.mask_fn is None
        and c.semantic_type not in {"phone", "email", "id_card", "bank"}
        and policy.cols.get(c.id) == ColumnRule.VISIBLE
    }
    used = {dims[ref.split(".")[-1]].column for ref in allowed} | {dims[time].column}
    if measure.column is not None:
        used.add(measure.column)
    if any(name not in cols for name in used):
        raise DocInvalid("unknown_metric")
    source_col = cols[measure.column] if measure.column is not None else None
    time_col = cols[dims[time].column]
    expected_dims = tuple((ref, cols[dims[ref.split(".")[-1]].column].id) for ref in allowed)
    if (
        binding.column_id != (source_col.id if source_col else None)
        or binding.time_column_id != time_col.id
        or binding.dimensions != expected_dims
        or binding.fingerprint
        != _metric_fingerprint(
            doc.settings.week_start,
            entry.dataset.id,
            measure,
            time,
            dims,
            cols,
            allowed,
            metric,
        )
    ):
        raise DocInvalid("semantic_source_drift")
    if time_col.engine_type != "DATE":
        raise DocInvalid("metric_type_unsupported")
    if grain is not None:
        time_dimension = dims[time]
        if (
            time_dimension.hidden
            or time_dimension.time is None
            or time_dimension.time.granularity != "day"
            or time_dimension.time.stored_as != "local"
            or len(query.dimensions) > 4
            or query.order
        ):
            raise DocInvalid("metric_query_invalid")
        for ref in query.dimensions:
            dimension = dims[ref.split(".")[-1]]
            if (
                dimension.hidden
                or dimension.type != "categorical"
                or cols[dimension.column].engine_type != "VARCHAR"
            ):
                raise DocInvalid("unknown_dimension")
        if grain == "day":
            buckets = (query.end - query.start).days
        else:
            last = query.end - timedelta(days=1)
            buckets = 12 * (last.year - query.start.year) + last.month - query.start.month + 1
        if buckets > 1000:
            raise DocInvalid("too_many_buckets")

    def literal(day: date) -> exp.Cast:
        return exp.Cast(this=exp.Literal.string(day.isoformat()), to=exp.DataType.build("DATE"))

    where_filters: list[exp.Expression] = []
    for term in query.where:
        dimension = dims[term.left.split(".")[-1]]
        column = cols[dimension.column]
        if isinstance(term, SimpleDateWindow):
            if (
                dimension.hidden
                or dimension.type != "time"
                or dimension.time is None
                or dimension.time.granularity != "day"
                or dimension.time.stored_as != "local"
                or column.engine_type != "DATE"
                or column.id == time_col.id
                or column.physical == time_col.physical
                or (term.left, column.id) not in binding.dimensions
            ):
                raise DocInvalid("unknown_dimension")
            predicate_column = exp.column(column.name, quoted=True)
            where_filters.append(
                exp.And(
                    this=exp.GTE(this=predicate_column.copy(), expression=literal(term.start)),
                    expression=exp.LT(this=predicate_column.copy(), expression=literal(term.end)),
                )
            )
            continue
        if (
            dimension.hidden
            or dimension.type != "categorical"
            or column.engine_type != "VARCHAR"
            or (term.left, column.id) not in binding.dimensions
        ):
            raise DocInvalid("unknown_dimension")
        predicate_column = exp.column(column.name, quoted=True)
        if isinstance(term, SimpleEquality):
            where_filters.append(
                exp.EQ(this=predicate_column, expression=exp.Literal.string(term.value))
            )
        else:
            where_filters.append(
                exp.In(
                    this=predicate_column,
                    expressions=[exp.Literal.string(value) for value in term.values],
                )
            )
    # Direct-column aggregates still require the checks above and the existing gateway below.
    col = exp.column(source_col.name, quoted=True) if source_col is not None else exp.Star()
    agg: exp.Expression
    if measure.agg == "count":
        agg = exp.Count(this=col)
    elif measure.agg == "count_distinct" and source_col is not None:
        agg = exp.Count(this=exp.Distinct(expressions=[col]))
    elif measure.agg == "sum" and source_col is not None:
        agg = exp.Sum(this=col)
    elif measure.agg == "avg" and source_col is not None:
        agg = exp.Avg(this=col)
    elif measure.agg == "min" and source_col is not None:
        agg = exp.Min(this=col)
    elif measure.agg == "max" and source_col is not None:
        agg = exp.Max(this=col)
    elif measure.agg == "median" and source_col is not None:
        agg = exp.Median(this=col)
    elif measure.agg == "percentile" and source_col is not None and measure.percentile is not None:
        probability = format(Decimal(str(measure.percentile)).scaleb(-2), "f")
        agg = exp.PercentileCont(this=col, expression=exp.Literal.number(probability))
    else:
        raise DocInvalid("metric_type_unsupported")
    output_names = []
    projections: list[exp.Expression] = []
    groups: list[exp.Expression] = []
    order_aliases = {metric.key: metric.key}
    for ref in query.dimensions:
        dimension = dims[ref.split(".")[-1]]
        value = exp.column(dimension.column, quoted=True)
        alias = f"{model_key}__{dimension.key}"
        order_aliases[ref] = alias
        output_names.append(alias)
        projections.append(
            exp.Alias(this=value.copy(), alias=exp.to_identifier(alias, quoted=True))
        )
        groups.append(value)
    output_names.append(metric.key)
    projections.append(exp.Alias(this=agg, alias=exp.to_identifier(metric.key, quoted=True)))
    time_expr = exp.column(time_col.name, quoted=True)
    bucket: exp.Expression | None = None
    if grain is not None:
        if "metric_time" in output_names:
            raise DocInvalid("metric_query_invalid")
        bucket = exp.DateTrunc(
            this=time_expr.copy(), unit=exp.Literal.string("DAY" if grain == "day" else "MONTH")
        )
        output_names.insert(0, "metric_time")
        projections.insert(
            0, exp.Alias(this=bucket.copy(), alias=exp.to_identifier("metric_time", quoted=True))
        )
        groups.insert(0, bucket.copy())

    logical = (
        exp.select(*projections)
        .from_(
            exp.Table(
                db=exp.to_identifier(entry.dataset.space, quoted=True),
                this=exp.to_identifier(entry.dataset.name, quoted=True),
            )
        )
        .where(
            exp.And(
                this=exp.GTE(this=time_expr.copy(), expression=literal(query.start)),
                expression=exp.LT(this=time_expr.copy(), expression=literal(query.end)),
            )
        )
    )
    if where_filters:
        clause = logical.args.get("where")
        if not isinstance(clause, exp.Where):
            raise DocInvalid("metric_query_invalid")
        condition: exp.Expression = clause.this
        for predicate in where_filters:
            condition = exp.And(this=condition, expression=predicate)
        logical.set("where", exp.Where(this=condition))
    if groups:
        logical = logical.group_by(*groups)
    ordering = query.order or ((SimpleOrder(metric.key, "desc"),) if groups else ())
    if bucket is not None:
        logical = logical.order_by(exp.Ordered(this=bucket.copy(), desc=False, nulls_first=False))
        ordering = ()
    if any(item.by not in order_aliases for item in ordering):
        raise DocInvalid("metric_query_invalid")
    if ordering:
        logical = logical.order_by(
            *(
                exp.Ordered(
                    this=exp.column(order_aliases[item.by], quoted=True),
                    desc=item.dir == "desc",
                    nulls_first=False,
                )
                for item in ordering
            )
        )
    sql = logical.sql(dialect="duckdb", identify=True, comments=False)
    try:
        plan = rewrite(sql, catalog, actor, grants, now, max_rows=query.max_rows)
    except GatewayError:
        raise DocInvalid("unknown_metric") from None
    if plan.datasets != (model.dataset,) or any(plan.output_masks) or plan.visible_relations:
        raise DocInvalid("unknown_metric")
    return CompiledSimple(sql, plan, tuple(output_names))
