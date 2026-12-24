"""Tenant-local grant writes: current actor, serialized policy version, CAS and audit."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

from datafoundation.audit.oplog import Actor, record
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.policy.decision import Grant, PolicyError
from datafoundation.policy.meta import (
    MetaDenied,
    authorize_grant_change,
    validate_shape,
)
from datafoundation.policy.repository import Snapshot, _grant, _json, load_snapshot_tx
from datafoundation.policy.schema import ontology_shapes, validate_filter_schema
from datafoundation.store import Database, Tx
from datafoundation.tenancy.features import FEATURE_SET, expand_features


@dataclass(frozen=True)
class GrantResult:
    id: UUID
    version: int
    policy_version: int


class PolicyConflict(PolicyError):
    pass


async def _context(
    tx: Tx,
    tenant: UUID,
    user: UUID,
) -> tuple[Snapshot, frozenset[str]]:
    # Serialize all changes to authorization before reading their previous state.
    if not await tx.fetchval("SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", tenant):
        raise MetaDenied("permission_denied")
    snapshot = await load_snapshot_tx(tx, tenant, user, "web")
    p = snapshot.principal
    rows = await tx.fetch("SELECT role_key,features FROM df.feature_grants")
    roles = p.roles | {p.account_role}
    features = expand_features(
        p.account_role,
        (f for r in rows if r["role_key"] in roles for f in r["features"]),
        (f for r in rows for f in r["features"]),
    )
    if "df.policy.manage" not in features:
        raise MetaDenied("permission_denied")
    return snapshot, features


async def _subject_exists(tx: Tx, g: Grant) -> bool:
    if g.subject_type == "everyone":
        return True
    if g.subject_type == "role":
        return bool(
            await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.org_roles WHERE key=$1)", g.subject_ref
            )
        )
    try:
        ref = UUID(g.subject_ref or "")
    except ValueError:
        return False
    if g.subject_type in {"department", "department_tree"}:
        return bool(
            await tx.fetchval("SELECT EXISTS(SELECT 1 FROM df.org_departments WHERE id=$1)", ref)
        )
    if g.subject_type == "member":
        return bool(
            await tx.fetchval("SELECT EXISTS(SELECT 1 FROM df.org_members WHERE id=$1)", ref)
        )
    if g.subject_type == "app":
        return bool(await tx.fetchval("SELECT EXISTS(SELECT 1 FROM df.apps WHERE id=$1)", ref))
    return False


async def _resource_exists(tx: Tx, g: Grant, snapshot: Snapshot) -> bool:
    if g.resource_type == "all":
        return True
    if g.resource_type == "space":
        if g.resource_ref in {"raw", "dwd", "dws", "ads", "zens"}:
            return True
        return bool(
            await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.sources WHERE key=$1)", g.resource_ref
            )
        )
    if g.resource_type == "metric":
        return bool(
            await tx.fetchval(
                """SELECT COALESCE((SELECT doc @> $1::jsonb FROM df.semantic_releases
                   ORDER BY seq DESC LIMIT 1),false)""",
                json.dumps({"metrics": [{"key": g.resource_ref}]}),
            )
        )
    try:
        ref = UUID(g.resource_ref or "")
    except ValueError:
        return False
    if g.resource_type == "dataset":
        return any(ds.id == ref for ds in snapshot.datasets)
    if g.resource_type == "source":
        return bool(await tx.fetchval("SELECT EXISTS(SELECT 1 FROM df.sources WHERE id=$1)", ref))
    if g.resource_type == "dashboard":
        return bool(
            await tx.fetchval("SELECT EXISTS(SELECT 1 FROM df.dashboards WHERE id=$1)", ref)
        )
    if g.resource_type == "data_api":
        return bool(await tx.fetchval("SELECT EXISTS(SELECT 1 FROM df.data_apis WHERE id=$1)", ref))
    if g.resource_type == "action":
        return bool(await tx.fetchval("SELECT EXISTS(SELECT 1 FROM df.actions WHERE id=$1)", ref))
    return False


def _document(g: Grant, note: str) -> dict[str, object]:
    return {
        "id": str(g.id),
        "subject_type": g.subject_type,
        "subject_ref": g.subject_ref,
        "resource_type": g.resource_type,
        "resource_ref": g.resource_ref,
        "actions": sorted(g.actions),
        "row_filter": g.row_filter,
        "column_rules": dict(g.column_rules),
        "column_default": g.column_default,
        "channels": sorted(g.channels) if g.channels is not None else None,
        "valid_from": g.valid_from.isoformat() if g.valid_from else None,
        "valid_until": g.valid_until.isoformat() if g.valid_until else None,
        "note": note,
    }


async def _bump(tx: Tx, tenant: UUID) -> int:
    version = await tx.fetchval(
        """UPDATE df.tenants SET policy_version=policy_version+1,updated_at=clock_timestamp()
            WHERE id=$1 RETURNING policy_version""",
        tenant,
    )
    if not isinstance(version, int):
        raise PolicyError("policy version unavailable")
    return version


async def save_grant(
    db: Database,
    tenant: UUID,
    user: UUID,
    proposed: Grant,
    *,
    expected_version: int | None = None,
    note: str = "",
) -> GrantResult:
    """Create or CAS update a tenant-local grant; no caller-supplied actor privileges."""
    if proposed.tenant_id != tenant or len(note) > 500:
        raise PolicyError("invalid grant")
    async with db.in_tenant(tenant) as tx:
        snap, features = await _context(tx, tenant, user)
        datasets = {d.id: d for d in snap.datasets}
        ds = next((d for d in snap.datasets if str(d.id) == proposed.resource_ref), None)
        new = validate_shape(proposed, ds)
        if not await _subject_exists(tx, new) or not await _resource_exists(tx, new, snap):
            raise PolicyError("unknown subject or resource")
        now = SYSTEM_CLOCK.now()
        if ds is not None and new.row_filter is not None:
            definitions = await tx.fetch("SELECT key,value_type,multi FROM df.user_attributes")
            attributes = {r["key"]: (r["value_type"], r["multi"]) for r in definitions}
            document = await tx.fetchval(
                """SELECT doc FROM df.zens_ontology_cache WHERE ontology_seq>0
                    AND checked_at > clock_timestamp()-interval '10 minutes'"""
            )
            validate_filter_schema(
                new,
                ds,
                snap.principal,
                now,
                attributes=attributes,
                ontology=ontology_shapes(_json(document)),
            )
        old = None
        previous: dict[str, object] | None = None
        if expected_version is not None:
            row = await tx.fetchrow("SELECT * FROM df.grants WHERE id=$1 FOR UPDATE", new.id)
            if row is None or row["version"] != expected_version:
                raise PolicyConflict("version_conflict")
            old = _grant(row, tenant)
            previous = _document(old, row["note"])
        else:
            new = replace(new, id=uuid4())
        if len(snap.grants) >= 5000 and old is None:
            raise PolicyError("too_many_grants")
        if (
            new.resource_type == "dataset"
            and sum(
                g.resource_type == "dataset"
                and g.resource_ref == new.resource_ref
                and (old is None or g.id != old.id)
                for g in snap.grants
            )
            >= 200
        ):
            raise PolicyError("too_many_grants")
        authorize_grant_change(
            snap.principal, features, snap.grants, datasets, now, before=old, after=new
        )
        action_order = ("discover", "query", "export", "write", "manage")
        actions = [a for a in action_order if a in new.actions]
        values = (
            new.id,
            tenant,
            new.subject_type,
            new.subject_ref,
            new.resource_type,
            new.resource_ref,
            actions,
            None if new.row_filter is None else json.dumps(new.row_filter, allow_nan=False),
            new.column_default,
            json.dumps(dict(new.column_rules)) if new.column_rules else None,
            sorted(new.channels) if new.channels is not None else None,
            new.valid_from,
            new.valid_until,
            note,
            user,
        )
        if old is None:
            version = await tx.fetchval(
                """INSERT INTO df.grants
                   (id,tenant_id,subject_type,subject_ref,resource_type,resource_ref,actions,
                    row_filter,column_default,column_rules,channels,valid_from,valid_until,
                    note,created_by,updated_by)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10::jsonb,$11,$12,$13,$14,$15,$15)
                   RETURNING version""",
                *values,
            )
        else:
            version = await tx.fetchval(
                """UPDATE df.grants SET subject_type=$3,subject_ref=$4,resource_type=$5,
                    resource_ref=$6,actions=$7,row_filter=$8::jsonb,column_default=$9,
                    column_rules=$10::jsonb,channels=$11,valid_from=$12,valid_until=$13,
                    note=$14,updated_by=$15,updated_at=clock_timestamp(),version=version+1
                   WHERE id=$1 AND tenant_id=$2 AND version=$16 RETURNING version""",
                *values,
                expected_version,
            )
        if not isinstance(version, int):
            raise PolicyConflict("version_conflict")
        policy_version = await _bump(tx, tenant)
        await record(
            tx,
            tenant_id=tenant,
            action="grant.create" if old is None else "grant.update",
            actor=Actor("member", str(user)),
            target_type="grant",
            target_id=str(new.id),
            before=previous,
            after=_document(new, note),
        )
        return GrantResult(new.id, version, policy_version)


async def delete_grant(
    db: Database,
    tenant: UUID,
    user: UUID,
    grant_id: UUID,
    expected_version: int,
) -> int:
    async with db.in_tenant(tenant) as tx:
        snap, features = await _context(tx, tenant, user)
        row = await tx.fetchrow("SELECT * FROM df.grants WHERE id=$1 FOR UPDATE", grant_id)
        if row is None or row["version"] != expected_version:
            raise PolicyConflict("version_conflict")
        old = _grant(row, tenant)
        authorize_grant_change(
            snap.principal,
            features,
            snap.grants,
            {d.id: d for d in snap.datasets},
            SYSTEM_CLOCK.now(),
            before=old,
            after=None,
        )
        await tx.execute(
            "DELETE FROM df.grants WHERE id=$1 AND version=$2", grant_id, expected_version
        )
        version = await _bump(tx, tenant)
        await record(
            tx,
            tenant_id=tenant,
            action="grant.delete",
            actor=Actor("member", str(user)),
            target_type="grant",
            target_id=str(old.id),
            before=_document(old, row["note"]),
        )
        return version


async def set_role_features(
    db: Database,
    tenant: UUID,
    user: UUID,
    role: str,
    proposed: frozenset[str],
) -> int:
    if role in {"owner", "external"} or not proposed <= FEATURE_SET:
        raise PolicyError("invalid feature grant")
    async with db.in_tenant(tenant) as tx:
        snap, features = await _context(tx, tenant, user)
        p = snap.principal
        if not await tx.fetchval("SELECT EXISTS(SELECT 1 FROM df.org_roles WHERE key=$1)", role):
            raise PolicyError("unknown role")
        current = await tx.fetchval(
            "SELECT features FROM df.feature_grants WHERE role_key=$1", role
        )
        previous = frozenset(current or ())
        if p.account_role != "owner":
            if role in p.roles | {p.account_role}:
                raise MetaDenied("self_grant_forbidden")
            if not (proposed - previous) <= features:
                raise MetaDenied("grant_exceeds_own:feature")
        await tx.execute(
            """INSERT INTO df.feature_grants(tenant_id,role_key,features,updated_by)
               VALUES($1,$2,$3,$4) ON CONFLICT(tenant_id,role_key)
               DO UPDATE SET features=EXCLUDED.features,updated_by=EXCLUDED.updated_by,
               updated_at=clock_timestamp()""",
            tenant,
            role,
            sorted(proposed),
            user,
        )
        version = await _bump(tx, tenant)
        await record(
            tx,
            tenant_id=tenant,
            action="feature_grant.update",
            actor=Actor("member", str(user)),
            target_type="role",
            target_id=role,
            before={"features": sorted(previous)},
            after={"features": sorted(proposed)},
        )
        return version
