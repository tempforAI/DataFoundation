"""Grant mutation guard (07 §11). Deliberately grants nothing on unresolved scope."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from uuid import UUID

from sqlglot import exp

from datafoundation.policy.decision import (
    DatasetSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
    closure,
    decide,
    decide_resource,
    subject_matches,
)
from datafoundation.policy.filters import FilterCompiler

_CHANNELS = frozenset({"web", "sql", "agent", "dashboard"})
_RESOURCE_ACTIONS = {
    "all": {"discover", "query", "export", "write", "manage"},
    "space": {"discover", "query", "export", "write", "manage"},
    "dataset": {"discover", "query", "export", "write", "manage"},
    "source": {"discover", "manage"},
    "metric": {"discover", "query", "manage"},
    "dashboard": {"discover", "query", "export", "manage"},
    "data_api": {"discover", "query", "manage"},
    "action": {"discover", "write", "manage"},
}


class MetaDenied(PolicyError):
    pass


def _channels(g: Grant) -> frozenset[str]:
    return (
        g.channels
        if g.channels is not None
        else (frozenset({"open_api"}) if g.subject_type == "app" else _CHANNELS)
    )


def validate_shape(g: Grant, ds: DatasetSpec | None) -> Grant:
    """Static grant validation, distinct from actor authorization and existence checks."""
    subject_types = {"role", "department", "department_tree", "member", "everyone", "app"}
    if (
        g.dangling
        or g.subject_type not in subject_types
        or (g.subject_ref is None) != (g.subject_type == "everyone")
        or g.subject_ref == ""
        or (g.subject_type == "role" and g.subject_ref == "external")
    ):
        raise PolicyError("invalid subject")
    if (
        (g.resource_ref is None) != (g.resource_type == "all")
        or g.resource_ref == ""
        or g.resource_type not in _RESOURCE_ACTIONS
    ):
        raise PolicyError("invalid resource")
    actions = closure(g.actions)
    if not actions <= _RESOURCE_ACTIONS[g.resource_type]:
        raise PolicyError("action_not_applicable")
    if g.row_filter is not None and (g.resource_type != "dataset" or "query" not in actions):
        raise PolicyError("row_filter_not_applicable")
    if g.column_rules and g.resource_type != "dataset":
        raise PolicyError("not_generic")
    if g.column_default not in {"visible", "by_sensitivity"} or (
        g.resource_type not in {"all", "space", "dataset"} and g.column_default != "by_sensitivity"
    ):
        raise PolicyError("invalid column default")
    if not _channels(g) or not _channels(g) <= (
        {"open_api"} if g.subject_type == "app" else _CHANNELS
    ):
        raise PolicyError("bad_channel")
    if (
        (g.valid_from is not None and g.valid_from.tzinfo is None)
        or (g.valid_until is not None and g.valid_until.tzinfo is None)
        or (
            g.valid_from is not None and g.valid_until is not None and g.valid_from >= g.valid_until
        )
    ):
        raise PolicyError("bad_validity")
    if g.resource_type == "dataset":
        if ds is None or ds.tenant_id != g.tenant_id or str(ds.id) != g.resource_ref:
            raise PolicyError("unknown_resource")
        if "write" in actions and ds.kind != "lake":
            raise PolicyError("action_not_applicable")
        active = {str(c.id) for c in ds.columns if not c.removed and not c.is_system}
        if not set(g.column_rules) <= active:
            raise PolicyError("unknown_column")
        if not set(g.column_rules.values()) <= {"visible", "mask", "hidden"}:
            raise PolicyError("bad_column_rule")
    return replace(g, actions=frozenset(actions))


def _non_elevating(old: Grant, new: Grant) -> bool:
    """Fast path when edit is demonstrably no wider, not just apparently restrictive."""
    return (
        old.tenant_id == new.tenant_id
        and old.subject_type == new.subject_type
        and old.subject_ref == new.subject_ref
        and old.resource_type == new.resource_type
        and old.resource_ref == new.resource_ref
        and closure(new.actions) <= closure(old.actions)
        and _channels(new) <= _channels(old)
        and (
            old.valid_from is None
            or (new.valid_from is not None and new.valid_from >= old.valid_from)
        )
        and (
            old.valid_until is None
            or (new.valid_until is not None and new.valid_until <= old.valid_until)
        )
        and (old.row_filter is None or old.row_filter == new.row_filter)
        and old.column_default == new.column_default
        and old.column_rules == new.column_rules
    )


def _unfiltered(d: exp.Expression) -> bool:
    # Only an actual unconditional grant qualifies. Do not infer from current context
    # predicates such as NOT FALSE or a temporarily unrestricted ontology result.
    return isinstance(d, exp.Boolean) and d.this is True


def authorize_grant_change(
    actor: PolicyPrincipal,
    features: frozenset[str],
    grants: tuple[Grant, ...],
    datasets: Mapping[UUID, DatasetSpec],
    now: datetime,
    *,
    before: Grant | None,
    after: Grant | None,
) -> None:
    if actor.kind != "member" or actor.user_id is None:
        raise MetaDenied("permission_denied")
    if "df.policy.manage" not in features:
        raise MetaDenied("permission_denied")
    if (before is None and after is None) or any(
        g is not None and g.tenant_id != actor.tenant_id for g in (before, after)
    ):
        raise MetaDenied("permission_denied")
    if actor.account_role == "owner":
        return
    for g in (before, after):
        if g is not None and g.subject_type != "everyone" and subject_matches(g, actor):
            raise MetaDenied("self_grant_forbidden")
    if after is None or (before is not None and _non_elevating(before, after)):
        return
    for channel in _channels(after):
        p = replace(actor, channel=channel)
        if channel not in _CHANNELS:
            raise MetaDenied("grant_exceeds_own")
        if after.resource_type in {"all", "space"}:
            # Future resources also need protection: a specific dataset grant is
            # never sufficient to delegate a whole space or the tenant wildcard.
            matching = [
                g
                for g in grants
                if subject_matches(g, p)
                and (
                    g.resource_type == "all"
                    or (
                        g.resource_type == after.resource_type
                        and g.resource_ref == after.resource_ref
                    )
                )
                and channel in _channels(g)
                and g.row_filter is None
                and not g.column_rules
                and (g.valid_from is None or g.valid_from <= now)
                and (g.valid_until is None or now < g.valid_until)
                and (g.column_default == "visible" or g.column_default == after.column_default)
            ]
            if not any(closure(after.actions) <= closure(g.actions) for g in matching):
                raise MetaDenied("grant_exceeds_own:resource")
        elif after.resource_type == "dataset":
            ds = next((d for d in datasets.values() if str(d.id) == after.resource_ref), None)
            if ds is None:
                raise MetaDenied("grant_exceeds_own:resource")
            # Delegate only unconditional, sufficiently wide row access. Synthetic
            # everyone grant measures maximum columns, not current actor's ABAC.
            for action in closure(after.actions):
                own = decide(p, ds, action, grants, now)
                if not own.allowed:
                    raise MetaDenied("grant_exceeds_own:action")
                if action in {"query", "export"} and (
                    not _unfiltered(own.rows)
                    or not any(g.id in own.grants and g.row_filter is None for g in grants)
                ):
                    raise MetaDenied("grant_exceeds_own:rows")
                proposed = replace(
                    after,
                    subject_type="everyone",
                    subject_ref=None,
                    row_filter=None,
                    valid_from=None,
                    valid_until=None,
                )
                new = decide(p, ds, action, (proposed,), now)
                if any(rule > own.cols.get(cid, 0) for cid, rule in new.cols.items()):
                    raise MetaDenied("grant_exceeds_own:column")
        else:
            for action in closure(after.actions):
                if not decide_resource(
                    p, after.resource_type, after.resource_ref or "", action, grants, now
                ):
                    raise MetaDenied("grant_exceeds_own:action")


def validate_literal_filter(
    g: Grant,
    ds: DatasetSpec,
    actor: PolicyPrincipal,
    now: datetime,
) -> None:
    """Validate literal-only filters. ABAC/inherit require schema validation."""
    if g.row_filter is None:
        return

    def needs_schema(node: object) -> bool:
        if isinstance(node, dict):
            return (
                "var" in node
                or "inherit_object" in node
                or any(needs_schema(v) for v in node.values())
            )
        if isinstance(node, list):
            return any(needs_schema(v) for v in node)
        return False

    if needs_schema(g.row_filter):
        raise PolicyError("schema validation required")
    FilterCompiler(actor, ds, now, {}).compile(g.row_filter)
