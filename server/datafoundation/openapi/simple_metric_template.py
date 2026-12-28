"""Reserved format-1 metric API date parameter binder.

No app authentication, credential, publication, quota, pagination executor, SQL,
or outbound call. This is a deliberately narrow pure first shape: one static
metric, fixed dimensions and grouped order, absolute DATE boundary parameters.
A later real app authorizer must not substitute the publisher's identity.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from datafoundation.semantic.simple_compile import SimpleOrder, SimpleQuery

_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_REF = re.compile(r"[a-z][a-z0-9_]{0,63}\.[a-z][a-z0-9_]{0,63}\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_SLOT = re.compile(r"\{\{([a-z][a-z0-9_]{0,63})\}\}\Z")
DateText = Annotated[str, Field(min_length=5, max_length=68)]


class TemplateInvalid(ValueError):
    def __init__(self, path: str) -> None:
        super().__init__("validation_failed")
        self.path = path


class _Shape(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RangeShape(_Shape):
    start: DateText = Field(alias="from")
    end: DateText = Field(alias="to")


class OrderShape(_Shape):
    by: str = Field(min_length=1, max_length=129)
    dir: Literal["asc", "desc"]


class QueryShape(_Shape):
    metrics: list[Annotated[str, Field(max_length=64)]] = Field(min_length=1, max_length=1)
    group_by: list[Annotated[str, Field(max_length=129)]] = Field(
        default_factory=list, max_length=4
    )
    where: list[object] = Field(default_factory=list, max_length=0)
    order: list[OrderShape] = Field(default_factory=list, max_length=3)
    compare: None = None
    time_range: RangeShape
    limit: int = Field(default=1000, ge=1, le=10_000)


class DefinitionShape(_Shape):
    query: QueryShape


class ParameterShape(_Shape):
    name: Annotated[str, Field(min_length=1, max_length=64)]
    type: Literal["date"]
    required: Literal[True]
    label: Annotated[str, Field(max_length=80)] | None = None


class OptionalParameterShape(_Shape):
    name: Annotated[str, Field(min_length=1, max_length=64)]
    type: Literal["date"]
    required: Literal[False]
    default: DateText
    label: Annotated[str, Field(max_length=80)] | None = None


@dataclass(frozen=True)
class Boundary:
    date_value: date | None
    parameter: str | None


@dataclass(frozen=True)
class SimpleMetricTemplate:
    metric: str
    dimensions: tuple[str, ...]
    start: Boundary
    end: Boundary
    parameters: tuple[str, ...]
    query_limit: int
    page_size_max: int
    order: tuple[SimpleOrder, ...] = ()
    defaults: tuple[tuple[str, date], ...] = ()


def _day(value: object, path: str) -> date:
    if type(value) is not str or not _DATE.fullmatch(value):
        raise TemplateInvalid(path)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise TemplateInvalid(path) from None


def _boundary(value: str, path: str) -> Boundary:
    match = _SLOT.fullmatch(value)
    if match:
        return Boundary(None, match.group(1))
    return Boundary(_day(value, path), None)


def parse_metric_template(
    definition: object, params: object, *, page_size_max: int = 10_000
) -> SimpleMetricTemplate:
    # Only the two date boundaries may be parameterized in this first slice.
    if type(page_size_max) is not int or not 1 <= page_size_max <= 10_000:
        raise TemplateInvalid("page_size_max")
    if (
        type(params) is not list
        or len(params) > 2
        or any(type(p) is not dict or type(p.get("required")) is not bool for p in params)
    ):
        raise TemplateInvalid("params")
    try:
        shape = DefinitionShape.model_validate(definition)
        declarations: list[ParameterShape | OptionalParameterShape] = [
            ParameterShape.model_validate(p)
            if p["required"] is True
            else OptionalParameterShape.model_validate(p)
            for p in params
        ]
    except ValidationError:
        raise TemplateInvalid("definition") from None
    q = shape.query
    metric = q.metrics[0]
    if (
        not _KEY.fullmatch(metric)
        or any(not _REF.fullmatch(d) for d in q.group_by)
        or len(set(q.group_by)) != len(q.group_by)
        or bool(q.order)
        and not q.group_by
        or any(item.by != metric and item.by not in q.group_by for item in q.order)
    ):
        raise TemplateInvalid("definition.query")
    start = _boundary(q.time_range.start, "definition.query.time_range.from")
    end = _boundary(q.time_range.end, "definition.query.time_range.to")
    used = {x.parameter for x in (start, end) if x.parameter is not None}
    declared = [d.name for d in declarations]
    if (
        any(not _KEY.fullmatch(k) for k in declared)
        or any(d.label is not None and "\x00" in d.label for d in declarations)
        or len(set(declared)) != len(declared)
        or used != set(declared)
    ):
        raise TemplateInvalid("params")
    defaults = tuple(
        sorted(
            (d.name, _day(d.default, "params"))
            for d in declarations
            if isinstance(d, OptionalParameterShape)
        )
    )
    default_dates = dict(defaults)
    start_value = (
        start.date_value if start.parameter is None else default_dates.get(start.parameter)
    )
    end_value = end.date_value if end.parameter is None else default_dates.get(end.parameter)
    if start_value is not None and end_value is not None:
        _range(start_value, end_value)
    return SimpleMetricTemplate(
        metric,
        tuple(q.group_by),
        start,
        end,
        tuple(sorted(declared)),
        q.limit,
        page_size_max,
        tuple(SimpleOrder(item.by, item.dir) for item in q.order),
        defaults,
    )


def _range(start: date, end: date) -> tuple[date, date]:
    try:
        after = end + timedelta(days=1)
    except OverflowError:
        raise TemplateInvalid("params") from None
    if not 0 < (after - start).days <= 3660:
        raise TemplateInvalid("params")
    return start, after


def bind_metric_template(
    template: SimpleMetricTemplate,
    params: Mapping[str, object],
    *,
    limit: int = 1000,
    offset: int = 0,
) -> SimpleQuery:
    """Produce typed data only; no permission or executable SQL is granted."""
    if (
        type(template) is not SimpleMetricTemplate
        or type(limit) is not int
        or not 1 <= limit <= min(template.page_size_max, template.query_limit)
        or type(offset) is not int
        or offset != 0
    ):
        raise TemplateInvalid("limit_or_offset")
    if (
        type(template.defaults) is not tuple
        or len(template.defaults) > 2
        or any(
            type(item) is not tuple
            or len(item) != 2
            or type(item[0]) is not str
            or type(item[1]) is not date
            for item in template.defaults
        )
    ):
        raise TemplateInvalid("params")
    defaults = dict(template.defaults)
    declared = set(template.parameters)
    if len(defaults) != len(template.defaults) or not set(defaults) <= declared:
        raise TemplateInvalid("params")
    provided = set(params)
    required = declared - set(defaults)
    if len(params) > 2 or not provided <= declared or not required <= provided:
        raise TemplateInvalid("params")

    def resolve(boundary: Boundary) -> date:
        if boundary.parameter is None and boundary.date_value is not None:
            return boundary.date_value
        if boundary.parameter is not None and boundary.date_value is None:
            if boundary.parameter in params:
                return _day(params[boundary.parameter], "params")
            if boundary.parameter in defaults:
                return defaults[boundary.parameter]
        raise TemplateInvalid("params")

    start, end = _range(resolve(template.start), resolve(template.end))
    return SimpleQuery(
        template.metric, template.dimensions, start, end, limit, order=template.order
    )
