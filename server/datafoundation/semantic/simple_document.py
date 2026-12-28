"""Initial format-1 semantic document subset, not a publication API.

Only direct column dimensions/measures and simple metrics on a single
registered source per metric. No entities/joins, arbitrary expressions,
filters, certified state, derived/ratio/cumulative metrics or execution.
Current authorization is an explicit prerequisite, not a durable grant.
Only reviewed public/internal direct inputs without a custom mask are admitted.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.policy.decision import (
    ColumnRule,
    ColumnSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
    decide,
)

_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_NUMERIC = re.compile(
    r"(?:TINYINT|SMALLINT|INTEGER|BIGINT|FLOAT|DOUBLE|DECIMAL\([1-9][0-9]?,[0-9]+\))\Z"
)
Name = Annotated[str, Field(min_length=1, max_length=30)]
Synonyms = Annotated[list[Annotated[str, Field(min_length=1, max_length=50)]], Field(max_length=20)]
MetricTag = Annotated[str, Field(min_length=1, max_length=20)]
MetricTags = Annotated[list[MetricTag], Field(max_length=10)]


class DocInvalid(ValueError):
    def __init__(self, code: str = "semantic_doc_invalid") -> None:
        super().__init__(code)
        self.code = code


class _Shape(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TimeShape(_Shape):
    granularity: Literal["second", "minute", "hour", "day"]
    stored_as: Literal["local", "utc"] = "local"


class Dimension(_Shape):
    key: str
    name: Name
    type: Literal["categorical", "time"]
    column: str
    description: Annotated[str, Field(max_length=200)] = ""
    synonyms: Synonyms = Field(default_factory=list)
    hidden: bool = False
    time: TimeShape | None = None


class Measure(_Shape):
    key: str
    name: Name
    agg: Literal["sum", "count", "count_distinct", "avg", "min", "max", "median", "percentile"]
    column: str | None = None
    percentile: Annotated[float, Field(gt=0, lt=100, allow_inf_nan=False)] | None = None
    time: str | None = None
    description: Annotated[str, Field(max_length=200)] = ""


class Model(_Shape):
    key: str
    name: Name
    dataset: str
    description: Annotated[str, Field(min_length=1, max_length=500)]
    synonyms: Synonyms = Field(default_factory=list)
    default_time: str | None = None
    entities: Annotated[list[object], Field(max_length=0)] = Field(default_factory=list)
    dimensions: Annotated[list[Dimension], Field(max_length=100)] = Field(default_factory=list)
    measures: Annotated[list[Measure], Field(max_length=100)] = Field(default_factory=list)


class SimpleParams(_Shape):
    measure: str


class Grain(_Shape):
    grain: Literal["day", "week", "month", "quarter", "year"] = "month"


class NumericDisplayFormat(_Shape):
    type: Literal["number", "percent", "duration"]
    decimals: Annotated[int, Field(ge=0, le=6)]


class CurrencyDisplayFormat(_Shape):
    type: Literal["currency"]
    decimals: Annotated[int, Field(ge=0, le=6)]
    currency: Literal["CNY"]


class Metric(_Shape):
    key: str
    name: Name
    synonyms: Synonyms = Field(default_factory=list)
    description: Annotated[str, Field(min_length=10, max_length=1000)]
    owner: None = None
    unit: Annotated[str, Field(max_length=10)] = ""
    # Keep legacy canonical documents byte-identical when display metadata is at its default.
    format: NumericDisplayFormat | CurrencyDisplayFormat = Field(
        default_factory=lambda: NumericDisplayFormat(type="number", decimals=2),
        discriminator="type",
        exclude_if=lambda value: value.type == "number" and value.decimals == 2,
    )
    tags: MetricTags = Field(default_factory=list, exclude_if=lambda value: not value)
    desired_direction: Literal["higher_is_better", "lower_is_better", "neutral"] = Field(
        default="neutral", exclude_if=lambda value: value == "neutral"
    )
    type: Literal["simple"]
    type_params: SimpleParams
    default_time: Grain = Field(default_factory=Grain)
    dimensions: Literal["auto"] | Annotated[list[str], Field(min_length=1, max_length=50)] = "auto"
    certification: Literal["draft"] = "draft"
    access: Literal["inherit", "restricted"] = "inherit"


class SemanticSettings(_Shape):
    week_start: Literal["monday", "sunday"] = "monday"


class SimpleDocument(_Shape):
    format: Literal[1]
    settings: SemanticSettings
    semantic_models: Annotated[list[Model], Field(max_length=200)]
    metrics: Annotated[list[Metric], Field(max_length=500)]


@dataclass(frozen=True)
class SimpleMetricBinding:
    key: str
    dataset_id: UUID
    model_key: str
    measure_key: str
    column_id: UUID | None
    time_column_id: UUID
    dimensions: tuple[tuple[str, UUID], ...]
    fingerprint: str = field(repr=False)


@dataclass(frozen=True)
class CheckedSimpleDocument:
    canonical_json: str = field(repr=False)
    bindings: tuple[SimpleMetricBinding, ...]


def _key(value: str) -> str:
    if not _KEY.fullmatch(value) or "__" in value:
        raise DocInvalid()
    return value


def _text(value: str) -> str:
    if "\x00" in value or value.strip() != value or not value.strip():
        raise DocInvalid()
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def _uniq(keys: list[str]) -> None:
    if len(set(keys)) != len(keys):
        raise DocInvalid()


def _bounded_document(raw: object) -> None:
    if type(raw) is not dict or type(raw.get("format")) is not int or raw["format"] != 1:
        raise DocInvalid()
    total = 0
    pending: list[tuple[object, int]] = [(raw, 0)]
    while pending:
        value, depth = pending.pop()
        if depth > 24:
            raise DocInvalid()
        total += 8
        if type(value) is dict:
            if len(value) > 500 or any(type(k) is not str or len(k) > 128 for k in value):
                raise DocInvalid()
            pending.extend((k, depth + 1) for k in value)
            pending.extend((v, depth + 1) for v in value.values())
        elif type(value) is list:
            if len(value) > 2000:
                raise DocInvalid()
            pending.extend((v, depth + 1) for v in value)
        elif type(value) is str:
            try:
                if "\x00" in value:
                    raise DocInvalid()
                total += len(value.encode("utf-8"))
            except UnicodeError:
                raise DocInvalid() from None
        elif type(value) is int:
            if value.bit_length() > 64:
                raise DocInvalid()
        elif type(value) is float:
            if not math.isfinite(value):
                raise DocInvalid()
        elif value is not None and type(value) is not bool:
            raise DocInvalid()
        if total > 512 * 1024 or len(pending) > 10_000:
            raise DocInvalid()


def _metric_fingerprint(
    week_start: str,
    dataset_id: UUID,
    measure: Measure,
    time: str,
    dims: Mapping[str, Dimension],
    cols: Mapping[str, ColumnSpec],
    allowed: list[str],
    metric: Metric,
) -> str:
    value = cols[measure.column] if measure.column is not None else None
    # Definition fingerprint intentionally excludes business display copy.
    used = {dims[ref.split(".")[1]].column for ref in allowed} | {dims[time].column}
    if value is not None:
        used.add(value.name)
    return hashlib.sha256(
        json.dumps(
            {
                "v": 1,
                "week_start": week_start,
                "dataset": str(dataset_id),
                "measure": {
                    "agg": measure.agg,
                    "column": measure.column,
                    "percentile": measure.percentile,
                    "time": time,
                },
                "dimensions": [
                    (d.key, d.type, d.column, d.time.model_dump() if d.time else None)
                    for d in sorted(dims.values(), key=lambda d: d.key)
                    if d.column in used
                ],
                "columns": [
                    (
                        str(cols[k].id),
                        cols[k].engine_type,
                        cols[k].semantic_type,
                        cols[k].sensitivity,
                    )
                    for k in sorted(used)
                ],
                "access": metric.access,
                "dimensions_allowed": sorted(allowed),
                "default_grain": metric.default_time.grain,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()


def validate_simple_document(
    raw: object,
    *,
    catalog: Mapping[str, CatalogEntry],
    publisher: PolicyPrincipal,
    features: frozenset[str],
    grants: tuple[Grant, ...],
    now: datetime,
) -> CheckedSimpleDocument:
    """Validate an internal draft subset against a trusted current catalog."""
    if (
        publisher.kind != "member"
        or publisher.user_id is None
        or "df.metric.manage" not in features
        or now.utcoffset() is None
    ):
        raise DocInvalid("permission_denied")
    _bounded_document(raw)
    try:
        doc = SimpleDocument.model_validate(raw)
    except ValidationError:
        raise DocInvalid() from None
    _uniq([_key(model.key) for model in doc.semantic_models])
    _uniq([_key(metric.key) for metric in doc.metrics])
    _uniq([m.dataset for m in doc.semantic_models])
    model_entries: dict[str, CatalogEntry] = {}
    model_dims: dict[str, dict[str, Dimension]] = {}
    model_measures: dict[str, dict[str, Measure]] = {}
    typed_columns: dict[str, dict[str, ColumnSpec]] = {}
    for model in doc.semantic_models:
        _text(model.name)
        _text(model.description)
        for text in model.synonyms:
            _text(text)
        entry = catalog.get(model.dataset)
        if (
            entry is None
            or entry.dataset.tenant_id != publisher.tenant_id
            or entry.dataset.kind not in {"lake", "federated"}
            or model.dataset != f"{entry.dataset.space}.{entry.dataset.name}"
        ):
            raise DocInvalid("ref_not_found")
        try:
            policy = decide(publisher, entry.dataset, "query", grants, now)
        except PolicyError:
            raise DocInvalid("ref_not_found") from None
        if not policy.allowed:
            raise DocInvalid("ref_not_found")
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
        _uniq([_key(d.key) for d in model.dimensions] + [_key(m.key) for m in model.measures])
        dims = {d.key: d for d in model.dimensions}
        measures = {m.key: m for m in model.measures}
        for d in model.dimensions:
            _text(d.name)
            col = cols.get(d.column)
            if col is None:
                raise DocInvalid("ref_not_found")
            if d.type == "time":
                if (
                    d.time is None
                    or col.engine_type not in {"DATE", "TIMESTAMP", "TIMESTAMPTZ"}
                    or (
                        col.engine_type == "DATE"
                        and (d.time.granularity != "day" or d.time.stored_as != "local")
                    )
                ):
                    raise DocInvalid("type_invalid")
            elif d.time is not None:
                raise DocInvalid("type_invalid")
        if model.measures and (
            model.default_time is None
            or model.default_time not in dims
            or dims[model.default_time].type != "time"
        ):
            raise DocInvalid("ref_not_found")
        for measure in model.measures:
            _text(measure.name)
            time = measure.time or model.default_time
            if time is None or time not in dims or dims[time].type != "time":
                raise DocInvalid("ref_not_found")
            col = cols.get(measure.column) if measure.column is not None else None
            if measure.column is not None and col is None:
                raise DocInvalid("ref_not_found")
            if measure.agg != "count" and col is None:
                raise DocInvalid("type_invalid")
            if (measure.percentile is not None) != (measure.agg == "percentile"):
                raise DocInvalid("type_invalid")
            if col and measure.agg not in {"count", "count_distinct"}:
                if (
                    col.semantic_type in {"money", "quantity", "duration", "percent"}
                    and _NUMERIC.fullmatch(col.engine_type)
                    and not (col.semantic_type == "percent" and measure.agg == "sum")
                ):
                    pass
                elif col.semantic_type == "time" and measure.agg in {"min", "max"}:
                    pass
                else:
                    raise DocInvalid("agg_incompatible")
            if (
                col
                and measure.agg == "count_distinct"
                and col.semantic_type in {None, "money", "quantity", "duration", "percent", "time"}
            ):
                raise DocInvalid("agg_incompatible")
        model_entries[model.key] = entry
        typed_columns[model.key] = cols
        model_dims[model.key] = dims
        model_measures[model.key] = measures
    result: list[SimpleMetricBinding] = []
    aliases: set[str] = set()
    for metric in doc.metrics:
        for text in [metric.name, *metric.synonyms]:
            normalized = _text(text)
            if normalized in aliases:
                raise DocInvalid("synonym_conflict")
            aliases.add(normalized)
        _text(metric.description)
        model_key, sep, measure_key = metric.type_params.measure.partition(".")
        if (
            not sep
            or model_key not in model_entries
            or measure_key not in model_measures[model_key]
        ):
            raise DocInvalid("ref_not_found")
        model = next(m for m in doc.semantic_models if m.key == model_key)
        measure = model_measures[model_key][measure_key]
        dims = model_dims[model_key]
        cols = typed_columns[model_key]
        time = measure.time or model.default_time
        if time is None:
            raise DocInvalid("ref_not_found")
        allowed = (
            [f"{model_key}.{d.key}" for d in dims.values() if not d.hidden]
            if metric.dimensions == "auto"
            else list(metric.dimensions)
        )
        _uniq(allowed)
        selections = []
        for ref in allowed:
            prefix, sep, dim_key = ref.partition(".")
            if not sep or prefix != model_key or dim_key not in dims or dims[dim_key].hidden:
                raise DocInvalid("dimension_unreachable")
            selections.append((ref, cols[dims[dim_key].column].id))
        source = model_entries[model_key].dataset
        value = cols[measure.column] if measure.column is not None else None
        time_col = cols[dims[time].column]
        fingerprint = _metric_fingerprint(
            doc.settings.week_start, source.id, measure, time, dims, cols, allowed, metric
        )
        result.append(
            SimpleMetricBinding(
                metric.key,
                source.id,
                model_key,
                measure_key,
                value.id if value else None,
                time_col.id,
                tuple(selections),
                fingerprint,
            )
        )
    doc.semantic_models.sort(key=lambda m: m.key)
    doc.metrics.sort(key=lambda m: m.key)
    canonical = (
        json.dumps(
            doc.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        + "\n"
    )
    return CheckedSimpleDocument(canonical, tuple(sorted(result, key=lambda m: m.key)))
