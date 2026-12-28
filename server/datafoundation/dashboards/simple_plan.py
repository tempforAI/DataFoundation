"""Reserved initial dashboard planning; no data execution, persistence or subscription.

Only absolute DATE ranges, one simple metric per card, time-range filters,
and a bounded AND of categorical string equalities, membership and secondary DATE ranges.
Each request is compiled against the *current* actor and catalog; saved structure
is not a permission. Unsupported query, chart and filter semantics fail closed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.policy.decision import Grant, PolicyPrincipal
from datafoundation.semantic.simple_compile import (
    CompiledSimple,
    SimpleDateWindow,
    SimpleEquality,
    SimpleMembership,
    SimpleOrder,
    SimpleQuery,
    compile_simple,
)
from datafoundation.semantic.simple_document import (
    CheckedSimpleDocument,
    DocInvalid,
    SimpleDocument,
    _bounded_document,
)

_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_DIMENSION = re.compile(r"[a-z][a-z0-9_]{0,63}\.[a-z][a-z0-9_]{0,63}\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
Title = Annotated[str, Field(min_length=1, max_length=120)]


class DashboardInvalid(ValueError):
    def __init__(self, path: str) -> None:
        super().__init__("dashboard_spec_invalid")
        self.path = path


class _Shape(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class DateRange(_Shape):
    start: str = Field(alias="from", min_length=10, max_length=10)
    end: str = Field(alias="to", min_length=10, max_length=10)


class TimeFilter(_Shape):
    key: str
    type: Literal["time_range"]
    name: Title
    default: DateRange


class Layout(_Shape):
    x: int = Field(ge=0, le=23)
    y: int = Field(ge=0, le=1000)
    w: int = Field(ge=1, le=24)
    h: int = Field(ge=1, le=1000)


class CategoricalEquality(_Shape):
    left: str = Field(min_length=3, max_length=129)
    op: Literal["eq"]
    value: str = Field(min_length=1, max_length=1000, repr=False)


CategoryValue = Annotated[str, Field(min_length=1, max_length=1000)]


class CategoricalMembership(_Shape):
    left: str = Field(min_length=3, max_length=129)
    op: Literal["in"]
    value: list[CategoryValue] = Field(min_length=1, max_length=1000, repr=False)


class TimeRangeCondition(_Shape):
    left: str = Field(min_length=3, max_length=129)
    op: Literal["in_range"]
    value: DateRange = Field(repr=False)


WhereCondition = Annotated[
    CategoricalEquality | CategoricalMembership | TimeRangeCondition, Field(discriminator="op")
]
EqualityGroup = Annotated[list[WhereCondition], Field(min_length=1, max_length=10)]


class Order(_Shape):
    by: str = Field(min_length=1, max_length=129)
    dir: Literal["asc", "desc"]


class Query(_Shape):
    metrics: list[str] = Field(min_length=1, max_length=1)
    group_by: list[str] = Field(default_factory=list, max_length=4)
    time_range: DateRange
    where: list[EqualityGroup] = Field(default_factory=list, max_length=1, repr=False)
    compare: None = None
    order: list[Order] = Field(default_factory=list, max_length=3)
    limit: int = Field(default=1000, ge=1, le=5000)


class Widget(_Shape):
    id: str
    type: Literal["kpi", "bar", "pie", "table"]
    title: Title
    query: Query
    use_filters: list[str] = Field(default_factory=list, max_length=1)
    layout: Layout


class Dashboard(_Shape):
    format: Literal[1]
    title: Title
    description: Annotated[str, Field(max_length=500)] = ""
    filters: list[TimeFilter] = Field(default_factory=list, max_length=6)
    widgets: list[Widget] = Field(min_length=1, max_length=20)
    refresh_minutes: int | None = Field(default=None, ge=1, le=1440)


@dataclass(frozen=True)
class CheckedDashboard:
    canonical_json: str = field(repr=False)


@dataclass(frozen=True)
class CardPlan:
    """Internal result only; never serialize the compiled SQL to a dashboard."""

    widget: str
    compiled: CompiledSimple | None = field(repr=False)
    error: Literal["metric_unavailable"] | None = None


def _days(value: DateRange, path: str) -> tuple[date, date]:
    try:
        if not _DATE.fullmatch(value.start) or not _DATE.fullmatch(value.end):
            raise ValueError
        start, end = date.fromisoformat(value.start), date.fromisoformat(value.end)
        exclusive = end + timedelta(days=1)
        if not 0 < (exclusive - start).days <= 3660:
            raise ValueError
        return start, exclusive
    except (ValueError, OverflowError):
        raise DashboardInvalid(path) from None


def _where_terms(
    query: Query, path: str
) -> tuple[SimpleEquality | SimpleMembership | SimpleDateWindow, ...]:
    terms: list[SimpleEquality | SimpleMembership | SimpleDateWindow] = []
    for j, group in enumerate(query.where):
        for k, term in enumerate(group):
            if isinstance(term, CategoricalEquality):
                terms.append(SimpleEquality(term.left, term.value))
            elif isinstance(term, CategoricalMembership):
                terms.append(SimpleMembership(term.left, tuple(term.value)))
            else:
                start, end = _days(term.value, f"{path}.where[{j}][{k}].value")
                terms.append(SimpleDateWindow(term.left, start, end))
    return tuple(terms)


def _parse(raw: object) -> Dashboard:
    try:
        _bounded_document(raw)
        doc = Dashboard.model_validate(raw)
    except (DocInvalid, ValidationError):
        raise DashboardInvalid("$") from None
    if not doc.title.strip() or any(not f.name.strip() for f in doc.filters):
        raise DashboardInvalid("title")
    keys = [f.key for f in doc.filters]
    if len(set(keys)) != len(keys) or any(not _KEY.fullmatch(k) for k in keys):
        raise DashboardInvalid("filters")
    for i, f in enumerate(doc.filters):
        _days(f.default, f"filters[{i}].default")
    seen: set[str] = set()
    rectangles: list[Layout] = []
    for i, w in enumerate(doc.widgets):
        path = f"widgets[{i}]"
        if not _KEY.fullmatch(w.id) or w.id in seen or not w.title.strip():
            raise DashboardInvalid(path)
        seen.add(w.id)
        query = w.query
        if (
            not _KEY.fullmatch(query.metrics[0])
            or any(not _DIMENSION.fullmatch(d) for d in query.group_by)
            or any(not _DIMENSION.fullmatch(term.left) for group in query.where for term in group)
            or len(set(query.group_by)) != len(query.group_by)
            or any(k not in keys for k in w.use_filters)
        ):
            raise DashboardInvalid(path + ".query")
        groups = len(query.group_by)
        if (
            (w.type == "kpi" and groups != 0)
            or (w.type == "bar" and groups not in {1, 2})
            or (w.type == "pie" and (groups != 1 or query.limit > 12))
        ):
            raise DashboardInvalid(path + ".query.group_by")
        _days(query.time_range, path + ".query.time_range")
        _where_terms(query, path + ".query")
        r = w.layout
        if r.x + r.w > 24 or any(
            r.x < p.x + p.w and p.x < r.x + r.w and r.y < p.y + p.h and p.y < r.y + r.h
            for p in rectangles
        ):
            raise DashboardInvalid(path + ".layout")
        rectangles.append(r)
    return doc


def _actual_actor(actor: PolicyPrincipal) -> None:
    if actor.kind != "member" or actor.user_id is None or actor.channel != "dashboard":
        raise DashboardInvalid("$")


def _compile(
    doc: Dashboard,
    semantic: CheckedSimpleDocument,
    *,
    catalog: Mapping[str, CatalogEntry],
    actor: PolicyPrincipal,
    grants: tuple[Grant, ...],
    now: datetime,
    overrides: Mapping[str, DateRange],
    requested: set[str],
    saving: bool,
) -> tuple[CardPlan, ...]:
    _actual_actor(actor)
    values = {f.key: f.default for f in doc.filters}
    if not overrides.keys() <= values.keys() or not requested <= {w.id for w in doc.widgets}:
        raise DashboardInvalid("filters")
    for key, value in overrides.items():
        _days(value, "filters")
        values[key] = value
    results: list[CardPlan] = []
    for i, widget in enumerate(doc.widgets):
        if widget.id not in requested:
            continue
        query = widget.query
        dates = values[widget.use_filters[0]] if widget.use_filters else query.time_range
        start, end = _days(dates, f"widgets[{i}].query.time_range")
        try:
            if widget.type == "pie":
                ref = query.group_by[0]
                model_key, _, dimension_key = ref.partition(".")
                semantic_doc = SimpleDocument.model_validate_json(semantic.canonical_json)
                matches = [
                    d
                    for model in semantic_doc.semantic_models
                    if model.key == model_key
                    for d in model.dimensions
                    if d.key == dimension_key and d.type == "categorical"
                ]
                if len(matches) != 1:
                    raise DocInvalid("unknown_dimension")
            compiled = compile_simple(
                semantic,
                SimpleQuery(
                    query.metrics[0],
                    tuple(query.group_by),
                    start,
                    end,
                    query.limit,
                    order=tuple(SimpleOrder(item.by, item.dir) for item in query.order),
                    where=_where_terms(query, f"widgets[{i}].query"),
                ),
                catalog=catalog,
                actor=actor,
                grants=grants,
                now=now,
            )
        except (DocInvalid, ValidationError):
            if saving:
                raise DashboardInvalid(f"widgets[{i}].query") from None
            results.append(CardPlan(widget.id, None, "metric_unavailable"))
        else:
            results.append(CardPlan(widget.id, compiled))
    return tuple(results)


def check_dashboard(
    raw: object,
    semantic: CheckedSimpleDocument,
    *,
    catalog: Mapping[str, CatalogEntry],
    actor: PolicyPrincipal,
    grants: tuple[Grant, ...],
    now: datetime,
) -> CheckedDashboard:
    doc = _parse(raw)
    _compile(
        doc,
        semantic,
        catalog=catalog,
        actor=actor,
        grants=grants,
        now=now,
        overrides={},
        requested={w.id for w in doc.widgets},
        saving=True,
    )
    return CheckedDashboard(doc.model_dump_json(by_alias=True))


def plan_dashboard(
    saved: CheckedDashboard,
    semantic: CheckedSimpleDocument,
    *,
    catalog: Mapping[str, CatalogEntry],
    actor: PolicyPrincipal,
    grants: tuple[Grant, ...],
    now: datetime,
    filters: Mapping[str, object],
    widgets: tuple[str, ...] | None = None,
) -> tuple[CardPlan, ...]:
    try:
        # This is a reserved internal value; the original checked structure is
        # still validated on every invocation.
        if type(saved) is not CheckedDashboard or len(saved.canonical_json) > 512 * 1024:
            raise DashboardInvalid("$")
        doc = _parse(json.loads(saved.canonical_json))
        if len(filters) > 6 or any(type(k) is not str for k in filters):
            raise DashboardInvalid("filters")
        overrides = {k: DateRange.model_validate(v) for k, v in filters.items()}
        if widgets is not None and (
            type(widgets) is not tuple
            or len(widgets) > 20
            or any(type(w) is not str for w in widgets)
            or len(set(widgets)) != len(widgets)
        ):
            raise DashboardInvalid("widgets")
    except (ValueError, TypeError, RecursionError, ValidationError):
        raise DashboardInvalid("$") from None
    return _compile(
        doc,
        semantic,
        catalog=catalog,
        actor=actor,
        grants=grants,
        now=now,
        overrides=overrides,
        requested=set(widgets) if widgets is not None else {w.id for w in doc.widgets},
        saving=False,
    )
