"""Tenant-bound policy input loader. Request identity must come from authenticated entry."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.policy.cache import BoundedCache, until_boundary
from datafoundation.policy.decision import (
    ColumnSpec,
    DatasetSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
)
from datafoundation.policy.native_system import parse_persisted_native
from datafoundation.store import Database
from datafoundation.store.db import Row, Tx


@dataclass(frozen=True)
class Snapshot:
    principal: PolicyPrincipal
    grants: tuple[Grant, ...]
    datasets: tuple[DatasetSpec, ...]


def _json(raw: object) -> object:
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _rules(raw: object) -> dict[str, str]:
    raw = _json(raw)
    if raw is None:
        return {}
    if not isinstance(raw, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) or v not in {"visible", "mask", "hidden"}
        for k, v in raw.items()
    ):
        raise PolicyError("bad stored column rules")
    return dict(raw)


def _grant(row: Row, tenant: UUID) -> Grant:
    return Grant(
        tenant,
        row["id"],
        row["subject_type"],
        row["subject_ref"],
        row["resource_type"],
        row["resource_ref"],
        frozenset(row["actions"]),
        _json(row["row_filter"]),
        row["column_default"],
        _rules(row["column_rules"]),
        None if row["channels"] is None else frozenset(row["channels"]),
        row["valid_from"],
        row["valid_until"],
    )


def _ancestors(dept: UUID | None, departments: dict[UUID, Row]) -> tuple[UUID, ...]:
    chain: list[UUID] = []
    while dept is not None:
        if dept in chain or dept not in departments:
            raise PolicyError("invalid organization tree")
        chain.append(dept)
        dept = departments[dept]["parent_id"]
    return tuple(chain)


def _attribute(raw: object, kind: str, multi: bool) -> object:
    raw = _json(raw)
    if raw is None or raw == []:
        return None
    if not isinstance(raw, list) or len(raw) > 100 or (not multi and len(raw) != 1):
        raise PolicyError("invalid stored attribute")
    valid: list[object] = []
    for v in raw:
        if kind == "string" and isinstance(v, str) and len(v) <= 1000:
            valid.append(v)
        elif kind == "number" and isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
            if not Decimal(str(v)).is_finite():
                raise PolicyError("invalid stored numeric attribute")
            valid.append(v)
        elif kind == "boolean" and isinstance(v, bool):
            valid.append(v)
        elif kind == "date" and isinstance(v, str):
            try:
                if date.fromisoformat(v).isoformat() != v:
                    raise ValueError
            except ValueError as exc:
                raise PolicyError("invalid stored date attribute") from exc
            valid.append(v)
        else:
            raise PolicyError("invalid stored attribute type")
    return tuple(valid) if multi else valid[0]


async def _attrs(
    tx: Tx,
    uid: UUID,
    chain: tuple[UUID, ...],
    departments: dict[UUID, Row],
) -> dict[str, object]:
    rows = await tx.fetch(
        """SELECT a.key,a.value_type,a.multi,a.source,a.dept_map,a.inherit_down,v.value_list
             FROM df.user_attributes a LEFT JOIN df.user_attribute_values v
               ON v.tenant_id=a.tenant_id AND v.attribute_id=a.id AND v.user_id=$1
              AND v.orphaned_at IS NULL AND v.source=a.source""",
        uid,
    )
    attrs: dict[str, object] = {}
    for row in rows:
        source = row["source"]
        raw = row["value_list"]
        if source == "dept_code":
            code = departments[chain[0]]["code"] if chain else ""
            raw = [code] if code else None
        elif source == "dept_map":
            mapping = _json(row["dept_map"])
            if not isinstance(mapping, dict):
                raise PolicyError("invalid department mapping")
            raw = None
            for dep in chain if row["inherit_down"] else chain[:1]:
                if str(dep) in mapping:
                    raw = mapping[str(dep)]
                    break
        attrs[row["key"]] = _attribute(raw, row["value_type"], row["multi"])
    return attrs


SnapshotKey = tuple[UUID, UUID, str, int, int, str, str, UUID | None]
SnapshotCache = BoundedCache[SnapshotKey, Snapshot]


def new_snapshot_cache() -> SnapshotCache:
    return BoundedCache(max_entries=5000, max_weight=250_000, ttl=600)


async def load_snapshot(
    db: Database,
    tenant_id: UUID,
    user_id: UUID,
    channel: str,
    *,
    stale_seconds: int = 600,
    cache: SnapshotCache | None = None,
) -> Snapshot:
    """Load member state; optional process cache is checked only after current DB validation."""
    async with db.in_tenant(tenant_id) as tx:
        return await _load_snapshot_tx(
            tx, tenant_id, user_id, channel, stale_seconds=stale_seconds, cache=cache
        )


async def load_snapshot_tx(
    tx: Tx,
    tenant_id: UUID,
    user_id: UUID,
    channel: str,
    *,
    stale_seconds: int = 600,
    dataset_ids: frozenset[UUID] | None = None,
) -> Snapshot:
    """No transaction cache; optional bounded target scope, never partial ACL."""
    return await _load_snapshot_tx(
        tx,
        tenant_id,
        user_id,
        channel,
        stale_seconds=stale_seconds,
        cache=None,
        dataset_ids=dataset_ids,
    )


async def _load_snapshot_tx(
    tx: Tx,
    tenant_id: UUID,
    user_id: UUID,
    channel: str,
    *,
    stale_seconds: int,
    cache: SnapshotCache | None,
    dataset_ids: frozenset[UUID] | None = None,
) -> Snapshot:
    if dataset_ids is not None and (
        cache is not None
        or len(dataset_ids) > 200
        or not all(isinstance(id_, UUID) for id_ in dataset_ids)
    ):
        raise PolicyError("invalid scoped policy targets")
    if not 60 <= stale_seconds <= 900:
        raise PolicyError("invalid freshness limit")
    if channel not in {"web", "sql", "agent", "dashboard"}:
        raise PolicyError("invalid member channel")
    tenant = await tx.fetchrow(
        """SELECT policy_version,org_authz_version,status,
                  org_synced_at > clock_timestamp()-make_interval(secs=>$2) AS fresh
             FROM df.tenants WHERE id=$1 FOR SHARE""",
        tenant_id,
        stale_seconds,
    )
    snap = await tx.fetchrow(
        """SELECT authz_version,timezone,
                  synced_at > clock_timestamp()-make_interval(secs=>$1) AS fresh
             FROM df.org_snapshots""",
        stale_seconds,
    )
    if (
        tenant is None
        or tenant["status"] != "active"
        or not tenant["fresh"]
        or snap is None
        or not snap["fresh"]
        or snap["authz_version"] != tenant["org_authz_version"]
    ):
        raise PolicyError("organization unavailable")
    member = await tx.fetchrow(
        "SELECT identity,status,department_id FROM df.org_members WHERE id=$1",
        user_id,
    )
    if member is None or member["status"] != "active":
        raise PolicyError("member unavailable")
    cache_key: SnapshotKey = (
        tenant_id,
        user_id,
        channel,
        snap["authz_version"],
        tenant["policy_version"],
        snap["timezone"],
        member["identity"],
        member["department_id"],
    )
    if cache is not None:
        cached = cache.get(cache_key)
        if cached is not None:
            # Never let downstream code mutate a cached policy or nested JSON tree.
            return copy.deepcopy(cached)
    departments = {
        r["id"]: r for r in await tx.fetch("SELECT id,parent_id,code FROM df.org_departments")
    }
    dept = member["department_id"]
    chain = _ancestors(dept, departments)
    tree = frozenset(
        d for d in departments if dept is not None and dept in _ancestors(d, departments)
    )
    roles = frozenset(
        r["role_key"]
        for r in await tx.fetch(
            "SELECT role_key FROM df.org_member_roles WHERE user_id=$1", user_id
        )
    )
    p = PolicyPrincipal(
        tenant_id=tenant_id,
        kind="member",
        channel=channel,
        user_id=user_id,
        account_role=member["identity"],
        department_id=dept,
        department_tree=tree,
        department_ancestors=frozenset(chain),
        roles=roles,
        attrs=await _attrs(tx, user_id, chain, departments),
        authz_version=snap["authz_version"],
        policy_version=tenant["policy_version"],
        timezone=snap["timezone"],
    )
    result = (
        await _catalog_snapshot(tx, p)
        if dataset_ids is None
        else await _catalog_snapshot(tx, p, dataset_ids=dataset_ids)
    )
    if cache is not None:
        boundary = tuple(x for g in result.grants for x in (g.valid_from, g.valid_until))
        weight = max(1, len(result.grants) + sum(len(d.columns) + 1 for d in result.datasets))
        cache.put(
            cache_key,
            copy.deepcopy(result),
            weight=weight,
            ttl=until_boundary(SYSTEM_CLOCK.now(), boundary),
        )
    return result


async def load_app_snapshot(db: Database, tenant_id: UUID, app_id: UUID) -> Snapshot:
    """Authenticated application principal; no member/all-user grant inheritance."""
    async with db.in_tenant(tenant_id) as tx:
        return await load_app_snapshot_tx(tx, tenant_id, app_id)


async def load_app_snapshot_tx(tx: Tx, tenant_id: UUID, app_id: UUID) -> Snapshot:
    tenant = await tx.fetchrow(
        "SELECT status,policy_version,org_authz_version FROM df.tenants WHERE id=$1 FOR SHARE",
        tenant_id,
    )
    app = await tx.fetchrow("SELECT status FROM df.apps WHERE id=$1", app_id)
    if tenant is None or tenant["status"] != "active" or app is None or app["status"] != "active":
        raise PolicyError("app unavailable")
    p = PolicyPrincipal(
        tenant_id,
        "app",
        "open_api",
        app_id=app_id,
        policy_version=tenant["policy_version"],
        authz_version=tenant["org_authz_version"],
    )
    return await _catalog_snapshot(tx, p)


async def _catalog_snapshot(
    tx: Tx, p: PolicyPrincipal, *, dataset_ids: frozenset[UUID] | None = None
) -> Snapshot:
    tenant_id = p.tenant_id
    grant_rows = await tx.fetch("SELECT * FROM df.grants ORDER BY id LIMIT 5001")
    if len(grant_rows) > 5000:
        raise PolicyError("too many grants")
    grants = tuple(_grant(r, tenant_id) for r in grant_rows)
    if dataset_ids is None:
        datasets = await tx.fetch(
            """SELECT id,space,name,kind,origin,last_snapshot_id,
                      CASE WHEN kind='lake' AND storage='ducklake' AND origin='sync' AND space='raw'
                           THEN physical::text END AS native_physical
               FROM df.datasets ORDER BY id"""
        )
        column_rows = await tx.fetch(
            """SELECT id,dataset_id,name,source_column,engine_type,sensitivity,
                      mask_fn,semantic_type,is_system,
                      removed_at FROM df.dataset_columns ORDER BY ordinal,id"""
        )
    elif not dataset_ids:
        datasets = []
        column_rows = []
    else:
        ids = sorted(dataset_ids)
        datasets = await tx.fetch(
            """SELECT id,space,name,kind,origin,last_snapshot_id,
                      CASE WHEN kind='lake' AND storage='ducklake' AND origin='sync' AND space='raw'
                           THEN physical::text END AS native_physical FROM df.datasets
               WHERE id=ANY($1::uuid[]) ORDER BY id""",
            ids,
        )
        column_rows = await tx.fetch(
            """SELECT id,dataset_id,name,source_column,engine_type,sensitivity,
                      mask_fn,semantic_type,is_system,
                      removed_at FROM df.dataset_columns WHERE dataset_id=ANY($1::uuid[])
                      ORDER BY dataset_id,ordinal,id LIMIT 20001""",
            ids,
        )
        if len(column_rows) > 20000:
            # An incomplete set of column identities/filter inputs cannot
            # safely authorize discover, even if some target columns are visible.
            raise PolicyError("scoped policy catalog too large")
    kinds = {r["id"]: r["kind"] for r in datasets}
    grouped: dict[UUID, list[ColumnSpec]] = {}
    for c in column_rows:
        # Source physical aliases are resolved here, never from a request.
        grouped.setdefault(c["dataset_id"], []).append(
            ColumnSpec(
                c["id"],
                c["name"],
                c["name"]
                if kinds.get(c["dataset_id"]) == "lake"
                else c["source_column"] or c["name"],
                c["engine_type"],
                c["sensitivity"],
                c["mask_fn"],
                c["removed_at"] is not None,
                semantic_type=c.get("semantic_type"),
                is_system=c["is_system"],
            )
        )
    # Mirror attribute mapping requires the mirror registration contract (P4).
    # Do not return an unprotected mirror without that mapping.
    catalog = tuple(
        DatasetSpec(
            tenant_id,
            r["id"],
            r["space"],
            r["name"],
            r["kind"],
            tuple(grouped.get(r["id"], [])),
            native_system_identity=parse_persisted_native(
                tenant_id,
                r["id"],
                r["name"],
                r["native_physical"],
                r["last_snapshot_id"],
            ),
        )
        for r in datasets
        if r["origin"] != "mirror"
    )
    return Snapshot(p, grants, catalog)
