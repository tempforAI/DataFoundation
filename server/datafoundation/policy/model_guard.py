"""07 §§2.4,9.5,11.9 guards for dataset refresh and system-model publication/run."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlglot import exp

from datafoundation.policy.decision import (
    ColumnRule,
    ColumnSpec,
    DatasetSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
    VisibleSet,
    decide,
)

_ORDER = {"public": 0, "internal": 1, "masked": 2, "secret": 3}
_SECRET_TYPES = {"id_card", "bank"}


@dataclass(frozen=True)
class ColumnSensitivity:
    sensitivity: str
    pending: bool
    semantic_type: str | None


def registration_sensitivity(semantic_type: str | None, *, refresh: bool) -> ColumnSensitivity:
    if semantic_type in _SECRET_TYPES:
        return ColumnSensitivity("secret", refresh, semantic_type)
    if refresh:
        return ColumnSensitivity("masked", True, semantic_type)
    if semantic_type in {"phone", "email"}:
        return ColumnSensitivity("masked", False, semantic_type)
    if semantic_type in {None, "money", "place"}:
        return ColumnSensitivity("internal", False, semantic_type)
    return ColumnSensitivity("public", False, semantic_type)


def authorize_sensitivity_change(
    p: PolicyPrincipal,
    features: frozenset[str],
    ds: DatasetSpec,
    column_id: UUID,
    sensitivity: str,
    grants: tuple[Grant, ...],
    now: datetime,
    *,
    visible_sets: Mapping[tuple[str, str], VisibleSet] | None = None,
) -> None:
    """Call before a metadata update and bump policy version in that same transaction."""
    if (
        p.kind != "member"
        or p.user_id is None
        or p.tenant_id != ds.tenant_id
        or "df.dataset.manage" not in features
    ):
        raise PolicyError("permission_denied")
    old = next((c for c in ds.columns if c.id == column_id and not c.removed), None)
    if old is None or old.sensitivity not in _ORDER or sensitivity not in _ORDER:
        raise PolicyError("validation_failed")
    if old.semantic_type in _SECRET_TYPES and sensitivity != "secret":
        raise PolicyError("validation_failed")
    if _ORDER[sensitivity] >= _ORDER[old.sensitivity] or p.account_role == "owner":
        return
    if "df.policy.manage" not in features:
        raise PolicyError("grant_exceeds_own:sensitivity")
    d = decide(p, ds, "query", grants, now, visible_sets=visible_sets)
    if not d.allowed or d.cols.get(column_id) != ColumnRule.VISIBLE:
        raise PolicyError("grant_exceeds_own:sensitivity")


def authorize_model_inputs(
    p: PolicyPrincipal,
    datasets: Mapping[UUID, DatasetSpec],
    references: Mapping[UUID, frozenset[UUID]],
    grants: tuple[Grant, ...],
    now: datetime,
    *,
    visible: Mapping[UUID, Mapping[tuple[str, str], VisibleSet]] | None = None,
) -> None:
    """Owner/current run principal must retain full unfiltered source-query rights."""
    if p.kind != "member" or p.user_id is None or p.channel not in {"web", "sql"}:
        raise PolicyError("model_source_forbidden")
    for ds_id, columns in references.items():
        ds = datasets.get(ds_id)
        if ds is None or ds.tenant_id != p.tenant_id:
            raise PolicyError("model_source_forbidden")
        d = decide(p, ds, "query", grants, now, visible_sets=(visible or {}).get(ds_id))
        if not d.allowed or not (isinstance(d.rows, exp.Boolean) and d.rows.this is True):
            raise PolicyError("model_source_forbidden")
        # A temporarily unrestricted visible set is not permission to materialize
        # every row on subsequent system-triggered executions.
        if p.account_role != "owner" and not any(
            g.id in d.grants and g.row_filter is None for g in grants
        ):
            raise PolicyError("model_source_forbidden")
        if any(d.cols.get(cid) != ColumnRule.VISIBLE for cid in columns):
            raise PolicyError("model_source_forbidden")


def lineage_sensitivity(columns: tuple[ColumnSpec, ...]) -> ColumnSensitivity:
    """The highest upstream sensitivity survives every projection and aggregation."""
    if not columns:
        return ColumnSensitivity("internal", False, None)
    if any(c.removed or c.sensitivity not in _ORDER for c in columns):
        raise PolicyError("unknown lineage")
    highest = max((c.sensitivity for c in columns), key=_ORDER.__getitem__)
    semantics = {c.semantic_type for c in columns}
    semantic = next(iter(semantics)) if len(semantics) == 1 else None
    return ColumnSensitivity(highest, False, semantic)
