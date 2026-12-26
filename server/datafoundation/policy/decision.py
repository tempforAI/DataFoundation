"""Data access decisions (07 §§4–10). No untrusted SQL or implicit system bypass."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from typing import cast
from uuid import UUID

from sqlglot import exp

from datafoundation.policy.native_system import SYSTEM_TYPES, NativeSystemIdentity


class PolicyError(ValueError):
    """Invalid or unavailable policy; callers must not execute."""


class ColumnRule(IntEnum):
    HIDDEN = 0
    MASK = 1
    VISIBLE = 2


@dataclass(frozen=True)
class PolicyPrincipal:
    tenant_id: UUID
    kind: str
    channel: str
    user_id: UUID | None = None
    app_id: UUID | None = None
    account_role: str = "member"
    department_id: UUID | None = None
    department_tree: frozenset[UUID] = frozenset()
    department_ancestors: frozenset[UUID] = frozenset()
    roles: frozenset[str] = frozenset()
    attrs: Mapping[str, object] = field(default_factory=dict)
    authz_version: int = 0
    policy_version: int = 0
    timezone: str = "Asia/Shanghai"


@dataclass(frozen=True)
class ColumnSpec:
    id: UUID
    name: str
    physical: str
    engine_type: str
    sensitivity: str
    mask_fn: str | None = None
    removed: bool = False
    object_property: str | None = None
    semantic_type: str | None = None
    is_system: bool = False


@dataclass(frozen=True)
class DatasetSpec:
    tenant_id: UUID
    id: UUID
    space: str
    name: str
    kind: str
    columns: tuple[ColumnSpec, ...]
    object_key: str | None = None
    native_system_identity: NativeSystemIdentity | None = None


@dataclass(frozen=True)
class Grant:
    tenant_id: UUID
    id: UUID
    subject_type: str
    subject_ref: str | None
    resource_type: str
    resource_ref: str | None
    actions: frozenset[str]
    row_filter: object = None
    column_default: str = "by_sensitivity"
    column_rules: Mapping[str, str] = field(default_factory=dict)
    channels: frozenset[str] | None = None
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    dangling: bool = False


@dataclass(frozen=True)
class VisibleSet:
    unrestricted: bool
    keys: tuple[tuple[str, ...], ...] = field(repr=False)
    hidden_properties: frozenset[str] = frozenset()


@dataclass(frozen=True)
class VisibleRelation:
    name: str
    keys: tuple[tuple[str, ...], ...] = field(repr=False)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    discoverable: bool
    rows: exp.Expression
    cols: Mapping[UUID, ColumnRule]
    grants: tuple[UUID, ...] = ()
    relations: tuple[VisibleRelation, ...] = ()
    reason: str = ""


_ACTIONS = {
    "discover": {"discover"},
    "query": {"query", "discover"},
    "export": {"export", "query", "discover"},
    "write": {"write", "discover"},
    "manage": {"manage", "discover"},
}
_SENSITIVITY = {
    "public": ColumnRule.VISIBLE,
    "internal": ColumnRule.VISIBLE,
    "masked": ColumnRule.MASK,
    "secret": ColumnRule.HIDDEN,
}


def closure(actions: frozenset[str]) -> set[str]:
    if not actions or not actions <= _ACTIONS.keys():
        raise PolicyError("invalid grant actions")
    return set().union(*(_ACTIONS[a] for a in actions))


def _valid_principal(p: PolicyPrincipal) -> bool:
    if p.kind == "member":
        return (
            p.user_id is not None
            and p.app_id is None
            and p.account_role in {"owner", "admin", "member"}
            and p.channel in {"web", "sql", "agent", "dashboard"}
            and "external" not in p.roles
        )
    return (
        p.kind == "app" and p.app_id is not None and p.user_id is None and p.channel == "open_api"
    )


def subject_matches(g: Grant, p: PolicyPrincipal) -> bool:
    if g.tenant_id != p.tenant_id or g.dangling:
        return False
    if p.kind == "app":
        return g.subject_type == "app" and g.subject_ref == str(p.app_id)
    if p.kind != "member":
        return False
    return {
        "everyone": g.subject_ref is None,
        "role": g.subject_ref in p.roles | {p.account_role},
        "member": g.subject_ref == str(p.user_id),
        "department": p.department_id is not None and g.subject_ref == str(p.department_id),
        "department_tree": g.subject_ref in {str(x) for x in p.department_ancestors},
    }.get(g.subject_type, False)


def _covers(g: Grant, ds: DatasetSpec) -> bool:
    return (
        (g.resource_type == "all" and g.resource_ref is None)
        or (g.resource_type == "space" and g.resource_ref == ds.space)
        or (g.resource_type == "dataset" and g.resource_ref == str(ds.id))
    )


def _rule(g: Grant, c: ColumnSpec) -> ColumnRule:
    if c.removed:
        return ColumnRule.HIDDEN
    if c.sensitivity not in _SENSITIVITY:
        raise PolicyError("unknown sensitivity")
    explicit = g.column_rules.get(str(c.id))
    if explicit is not None:
        try:
            return ColumnRule[explicit.upper()]
        except KeyError as exc:
            raise PolicyError("unknown column rule") from exc
    if g.column_default == "visible":
        return ColumnRule.VISIBLE
    if g.column_default == "by_sensitivity":
        return _SENSITIVITY[c.sensitivity]
    raise PolicyError("unknown column default")


def decide(
    p: PolicyPrincipal,
    ds: DatasetSpec,
    action: str,
    grants: tuple[Grant, ...],
    now: datetime,
    *,
    visible_sets: Mapping[tuple[str, str], VisibleSet] | None = None,
    explicit_system: frozenset[str] = frozenset(),
) -> Decision:
    from datafoundation.policy.filters import FilterCompiler

    denied = Decision(False, False, exp.false(), {}, reason="not_applicable")
    if (
        not _valid_principal(p)
        or p.tenant_id != ds.tenant_id
        or action not in _ACTIONS
        or (action == "write" and ds.kind != "lake")
        or now.tzinfo is None
    ):
        return denied
    if ds.kind not in {"federated", "lake", "api"}:
        return denied
    if len({c.id for c in ds.columns}) != len(ds.columns):
        raise PolicyError("duplicate column id")
    systems = [c for c in ds.columns if c.is_system and not c.removed]
    if systems:
        identity = ds.native_system_identity
        if (
            type(identity) is not NativeSystemIdentity
            or (identity.tenant, identity.dataset, identity.name) != (ds.tenant_id, ds.id, ds.name)
            or ds.kind != "lake"
            or ds.space != "raw"
            or {c.name for c in systems} != set(SYSTEM_TYPES)
            or len(systems) != len(SYSTEM_TYPES)
            or any(
                c.physical != c.name
                or c.engine_type != SYSTEM_TYPES.get(c.name)
                or c.sensitivity != "secret"
                or c.mask_fn is not None
                or c.semantic_type is not None
                or c.object_property is not None
                for c in systems
            )
        ):
            # Soft-delete and any unproved system shape remain unavailable.
            raise PolicyError("native system shape unavailable")
    owner = p.kind == "member" and p.account_role == "owner"
    if owner:
        cols = {c.id: ColumnRule.HIDDEN if c.removed else ColumnRule.VISIBLE for c in ds.columns}
        rows: exp.Expression = exp.true()
        selected: list[Grant] = []
        relations: list[VisibleRelation] = []
    else:
        applicable = [
            g
            for g in grants
            if subject_matches(g, p)
            and _covers(g, ds)
            and (g.channels is None or p.channel in g.channels)
            and (g.valid_from is None or g.valid_from <= now)
            and (g.valid_until is None or now < g.valid_until)
        ]
        selected = [g for g in applicable if action in closure(g.actions)]
        if not selected:
            return Decision(
                False,
                any("discover" in closure(g.actions) for g in applicable),
                exp.false(),
                {},
                reason="action_missing",
            )
        cols = {c.id: ColumnRule.HIDDEN for c in ds.columns}
        compiler = FilterCompiler(p, ds, now, visible_sets or {})
        predicates: list[exp.Expression] = []
        for g in selected:
            if g.resource_type != "dataset" and (g.row_filter is not None or g.column_rules):
                raise PolicyError("generic grant contains restricted policy")
            condition, hidden = compiler.compile(g.row_filter)
            predicates.append(condition)
            for c in ds.columns:
                rule = _rule(g, c)
                if c.object_property is not None and c.object_property in hidden:
                    rule = ColumnRule.HIDDEN
                cols[c.id] = max(cols[c.id], rule)
        if any(isinstance(x, exp.Boolean) and x.this is True for x in predicates):
            rows = exp.true()
        else:
            rows = (
                cast(exp.Expression, exp.or_(*predicates)) if len(predicates) > 1 else predicates[0]
            )
        relations = compiler.relations
    for c in ds.columns:
        if c.sensitivity not in _SENSITIVITY:
            raise PolicyError("unknown sensitivity")
        if p.channel == "agent":
            cols[c.id] = min(cols[c.id], _SENSITIVITY[c.sensitivity])
        if c.is_system and not (
            not c.removed
            and owner
            and action == "query"
            and p.channel in {"sql", "web"}
            and c.name in explicit_system
        ):
            cols[c.id] = ColumnRule.HIDDEN
    # A system-only field must not create discover/query eligibility.
    if all(cols[c.id] == ColumnRule.HIDDEN for c in ds.columns if not c.is_system):
        return Decision(False, True, exp.false(), {}, reason="all_columns_hidden")
    return Decision(True, True, rows, cols, tuple(g.id for g in selected), tuple(relations))


def decide_resource(
    p: PolicyPrincipal,
    resource_type: str,
    resource_ref: str,
    action: str,
    grants: tuple[Grant, ...],
    now: datetime,
) -> bool:
    """Non-dataset resource permissions (source grants never cover datasets)."""
    allowed_actions = {
        "source": {"discover", "manage"},
        "metric": {"discover", "query", "manage"},
        "dashboard": {"discover", "query", "export", "manage"},
        "data_api": {"discover", "query", "manage"},
        "action": {"discover", "write", "manage"},
    }
    if (
        not _valid_principal(p)
        or action not in allowed_actions.get(resource_type, set())
        or not resource_ref
        or now.tzinfo is None
    ):
        return False
    if p.kind == "member" and p.account_role == "owner":
        return True
    return any(
        subject_matches(g, p)
        and g.resource_type == resource_type
        and g.resource_ref == resource_ref
        and (g.channels is None or p.channel in g.channels)
        and (g.valid_from is None or g.valid_from <= now)
        and (g.valid_until is None or now < g.valid_until)
        and action in closure(g.actions)
        for g in grants
    )
