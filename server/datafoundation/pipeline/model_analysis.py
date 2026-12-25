"""Phase-two model analysis using the production gateway (08 §7.2–7.3).

Only dependency and conservative input-sensitivity metadata is returned; not
SQL for execution or materialization. Actual DESCRIBE, per-output lineage,
versions, lake identities, native transaction and registry remain separate.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from uuid import UUID

from sqlglot import exp

from datafoundation.gateway.rewrite import CatalogEntry, GatewayError, rewrite
from datafoundation.gateway.syntax import _parse_single
from datafoundation.pipeline.model_graph import (
    Layer,
    Materialization,
    ModelGraphInvalid,
    check_reference,
)
from datafoundation.policy.decision import (
    ColumnSpec,
    DatasetSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
)
from datafoundation.policy.model_guard import authorize_model_inputs, lineage_sensitivity


@dataclass(frozen=True)
class ModelAnalysis:
    dependencies: tuple[UUID, ...]
    referenced_columns: Mapping[UUID, frozenset[UUID]]
    # Deliberately an upper bound over all referenced input columns, including
    # filters. It is NOT exact output-column lineage or permission to lower it.
    conservative_sensitivity: str


def analyze_model(
    sql: str,
    *,
    layer: Layer,
    materialization: Materialization,
    catalog: Mapping[str, CatalogEntry],
    owner: PolicyPrincipal,
    features: frozenset[str],
    grants: tuple[Grant, ...],
    now: datetime,
) -> ModelAnalysis:
    """Reuse production AST and authorization; never execute or return SQL."""
    if (
        owner.kind != "member"
        or not isinstance(owner.user_id, UUID)
        or "df.pipeline.manage" not in features
        or now.utcoffset() is None
    ):
        raise ModelGraphInvalid("model_source_forbidden")
    try:
        if not isinstance(sql, str) or not sql.strip() or len(sql.encode("utf-8")) > 100_000:
            raise ModelGraphInvalid("model_sql_invalid")
    except UnicodeError:
        raise ModelGraphInvalid("model_sql_invalid") from None
    if layer not in ("dwd", "dws", "ads") or materialization not in (
        "view",
        "table",
        "incremental",
    ):
        raise ModelGraphInvalid("model_layer_violation")
    try:
        root = _parse_single(sql)
        # The general interactive gateway supports bounded generate_series.
        # Model definitions do not allow any table function. Incremental
        # {{ last_value }} templates need a future typed binder, not substitution.
        if not isinstance(root, exp.Select) or any(
            not isinstance(table.this, exp.Identifier) for table in root.find_all(exp.Table)
        ):
            raise ModelGraphInvalid("model_sql_invalid")
        # The gateway returns dependency/column metadata after real AST checks.
        # A tiny bound is only for planning: never materialize using this SQL.
        planned = rewrite(sql, catalog, owner, grants, now, purpose="query", max_rows=1)
    except GatewayError as exc:
        if exc.code == "dataset_not_found":
            raise ModelGraphInvalid("model_ref_not_found") from None
        if exc.code in ("dataset_query_forbidden", "policy_error"):
            raise ModelGraphInvalid("model_source_forbidden") from None
        if exc.code == "api_dataset_not_queryable":
            raise ModelGraphInvalid("model_layer_violation") from None
        raise ModelGraphInvalid("model_sql_invalid") from None
    if not planned.datasets:
        # Conservative first primitive: the model must have registered inputs.
        raise ModelGraphInvalid("model_ref_not_found")
    datasets: dict[UUID, DatasetSpec] = {}
    references: dict[UUID, set[UUID]] = {}
    by_key: dict[str, DatasetSpec] = {}
    for key in planned.datasets:
        entry = catalog.get(key)
        if entry is None or entry.dataset.tenant_id != owner.tenant_id:
            raise ModelGraphInvalid("model_ref_not_found")
        dataset = entry.dataset
        check_reference(layer, materialization, dataset)
        if materialization == "view" and entry.physical[0] != "lake":
            raise ModelGraphInvalid("model_layer_violation")
        if dataset.id in datasets and datasets[dataset.id] != dataset:
            raise ModelGraphInvalid("model_ref_not_found")
        datasets[dataset.id] = dataset
        by_key[key] = dataset
        references.setdefault(dataset.id, set())
    collected: list[ColumnSpec] = []
    for key, name, rule in planned.referenced_columns:
        ref_dataset = by_key.get(key)
        if ref_dataset is None:
            raise ModelGraphInvalid("model_ref_not_found")
        columns = [c for c in ref_dataset.columns if c.name == name and not c.removed]
        if len(columns) != 1 or rule != "visible":
            raise ModelGraphInvalid("model_source_forbidden")
        references[ref_dataset.id].add(columns[0].id)
        collected.append(columns[0])
    if any(planned.output_masks):
        raise ModelGraphInvalid("model_source_forbidden")
    # COUNT(*) may have zero column references, but still observes all rows.
    # Every referenced dataset must pass the full, unfiltered policy check.
    frozen = {ds_id: frozenset(cols) for ds_id, cols in references.items()}
    try:
        authorize_model_inputs(owner, datasets, frozen, grants, now)
        sensitivity = lineage_sensitivity(tuple(collected)).sensitivity
    except PolicyError:
        raise ModelGraphInvalid("model_source_forbidden") from None
    return ModelAnalysis(
        tuple(sorted(datasets, key=lambda id: id.hex)), MappingProxyType(frozen), sensitivity
    )
