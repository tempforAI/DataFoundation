"""Reserved first model output plan for direct single-lake projections.

This is an intentionally narrow exact lineage subset, not an alternative
gateway. It never returns a user's raw SQL as an execution plan, authorizes
a native write or publishes a model. Computation, filters, joins, aggregates,
wildcards, multiple sources and non-lake references remain for later proofs.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from sqlglot import exp

from datafoundation.engine.lake_sync_append import LakeTarget
from datafoundation.gateway.rewrite import CatalogEntry, GatewayError, Rewritten, rewrite
from datafoundation.gateway.syntax import _parse_single
from datafoundation.pipeline.model_analysis import analyze_model
from datafoundation.pipeline.model_graph import Layer, Materialization, ModelGraphInvalid
from datafoundation.policy.decision import Grant, PolicyPrincipal

_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")


@dataclass(frozen=True)
class DirectOutput:
    name: str
    source_dataset_id: UUID
    source_column_id: UUID
    engine_type: str
    sensitivity: str
    semantic_type: str | None


@dataclass(frozen=True)
class DirectModelPlan:
    target: LakeTarget
    snapshot_id: int
    owner: PolicyPrincipal = field(repr=False)
    layer: Layer
    materialization: Materialization
    columns: tuple[DirectOutput, ...]
    rewritten: Rewritten = field(repr=False)


def prepare_direct_model(
    sql: str,
    *,
    layer: Layer,
    materialization: Materialization,
    catalog: Mapping[str, CatalogEntry],
    owner: PolicyPrincipal,
    features: frozenset[str],
    grants: tuple[Grant, ...],
    now: datetime,
    target: LakeTarget,
    snapshot_id: int,
) -> DirectModelPlan:
    """Exact direct column lineage, then real gateway SQL only for DESCRIBE."""
    if (
        type(target) is not LakeTarget
        or target.tenant_id != owner.tenant_id
        or type(snapshot_id) is not int
        or not 1 <= snapshot_id < 2**63
        or materialization not in {"view", "table"}
    ):
        raise ModelGraphInvalid("model_source_forbidden")
    analysis = analyze_model(
        sql,
        layer=layer,
        materialization=materialization,
        catalog=catalog,
        owner=owner,
        features=features,
        grants=grants,
        now=now,
    )
    if analysis.dependencies != (target.dataset_id,):
        raise ModelGraphInvalid("model_source_forbidden")
    try:
        root = _parse_single(sql)
        if not isinstance(root, exp.Select) or any(
            key not in {"expressions", "from_"} and value is not None and value is not False
            for key, value in root.args.items()
        ):
            raise ModelGraphInvalid("model_sql_invalid")
        source = root.args.get("from_")
        if not isinstance(source, exp.From) or not isinstance(source.this, exp.Table):
            raise ModelGraphInvalid("model_sql_invalid")
        table = source.this
        if (
            not isinstance(table.this, exp.Identifier)
            or table.catalog
            or table.db != "raw"
            or table.name != target.name
            or any(
                key not in {"this", "db", "alias"} and value is not None
                for key, value in table.args.items()
            )
        ):
            raise ModelGraphInvalid("model_source_forbidden")
        if isinstance(table.args.get("alias"), exp.TableAlias) and table.args["alias"].columns:
            raise ModelGraphInvalid("model_sql_invalid")
        logical = f"raw.{target.name}"
        entry = catalog.get(logical)
        if (
            entry is None
            or entry.dataset.id != target.dataset_id
            or entry.dataset.kind != "lake"
            or entry.physical != ("lake", "raw", target.name)
        ):
            raise ModelGraphInvalid("model_source_forbidden")
        columns: list[DirectOutput] = []
        for selection in root.expressions:
            bare = selection.this if isinstance(selection, exp.Alias) else selection
            output = selection.alias_or_name
            if (
                not isinstance(bare, exp.Column)
                or not isinstance(bare.this, exp.Identifier)
                or bare.catalog
                or bare.db
                or bare.table not in ("", table.alias_or_name)
                or not _NAME.fullmatch(output)
                or output.startswith(("df_", "_"))
            ):
                raise ModelGraphInvalid("model_sql_invalid")
            found = [c for c in entry.dataset.columns if c.name == bare.name and not c.removed]
            if len(found) != 1:
                raise ModelGraphInvalid("model_source_forbidden")
            col = found[0]
            columns.append(
                DirectOutput(
                    output,
                    target.dataset_id,
                    col.id,
                    col.engine_type,
                    col.sensitivity,
                    col.semantic_type,
                )
            )
        if (
            not 1 <= len(columns) <= 128
            or len({c.name for c in columns}) != len(columns)
            or analysis.referenced_columns[target.dataset_id]
            != frozenset(c.source_column_id for c in columns)
        ):
            raise ModelGraphInvalid("model_sql_invalid")
        rewritten = rewrite(sql, catalog, owner, grants, now, max_rows=1)
        if (
            rewritten.datasets != (logical,)
            or rewritten.visible_relations
            or any(rewritten.output_masks)
            or len(rewritten.output_masks) != len(columns)
        ):
            raise ModelGraphInvalid("model_source_forbidden")
    except GatewayError:
        raise ModelGraphInvalid("model_sql_invalid") from None
    return DirectModelPlan(
        target, snapshot_id, owner, layer, materialization, tuple(columns), rewritten
    )
