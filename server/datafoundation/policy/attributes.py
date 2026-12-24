"""Attribute writes (07 §8): validate typed values and prevent self-escalation."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from datafoundation.audit.oplog import Actor, record
from datafoundation.policy.decision import PolicyError
from datafoundation.policy.meta import MetaDenied
from datafoundation.policy.repository import _attribute, load_snapshot_tx
from datafoundation.policy.service import _bump, _context
from datafoundation.store import Database, Tx


@dataclass(frozen=True)
class AttributeDefinition:
    key: str
    label: str
    value_type: str
    source: str
    multi: bool = False
    dept_map: Mapping[UUID, tuple[object, ...]] = field(default_factory=dict)
    inherit_down: bool = True
    description: str = ""


def _validate_value(raw: tuple[object, ...], value_type: str, multi: bool) -> object:
    try:
        return _attribute(list(raw), value_type, multi)
    except (TypeError, ValueError) as exc:
        raise PolicyError("invalid attribute value") from exc


def validate_definition(definition: AttributeDefinition) -> None:
    d = definition
    if (
        not re.fullmatch("[a-z][a-z0-9_]{0,62}", d.key)
        or not 1 <= len(d.label) <= 50
        or len(d.description) > 200
        or d.value_type not in {"string", "number", "date", "boolean"}
        or d.source not in {"manual", "import", "dept_code", "dept_map"}
        or (d.source == "dept_code" and (d.value_type != "string" or d.multi))
        or (d.source != "dept_map" and d.dept_map)
    ):
        raise PolicyError("invalid attribute definition")
    if len(d.dept_map) > 5000:
        raise PolicyError("too many department mappings")
    for k, values in d.dept_map.items():
        if not isinstance(k, UUID) or not values:
            raise PolicyError("invalid department mapping")
        _validate_value(values, d.value_type, d.multi)


def references_attribute(node: object, key: str) -> bool:
    """Exact JSON variable reference; never interpolated into SQL."""
    stack = [node]
    while stack:
        part = stack.pop()
        if isinstance(part, dict):
            if part.get("var") == f"$user.attr.{key}":
                return True
            stack.extend(part.values())
        elif isinstance(part, list):
            stack.extend(part)
    return False


async def _same_actor_value(
    tx: Tx,
    tenant: UUID,
    user: UUID,
    role: str,
    key: str,
    previous: object,
) -> None:
    if role != "owner":
        after = await load_snapshot_tx(tx, tenant, user, "web")
        if after.principal.attrs.get(key) != previous:
            raise MetaDenied("self_grant_forbidden")


async def save_attribute_definition(
    db: Database,
    tenant: UUID,
    user: UUID,
    definition: AttributeDefinition,
    *,
    attribute_id: UUID | None = None,
) -> UUID:
    validate_definition(definition)
    d = definition
    async with db.in_tenant(tenant) as tx:
        snap, _features = await _context(tx, tenant, user)
        if d.source == "dept_map":
            departments = {r["id"] for r in await tx.fetch("SELECT id FROM df.org_departments")}
            if not d.dept_map.keys() <= departments:
                raise PolicyError("unknown department")
        if attribute_id is None:
            aid = uuid4()
        else:
            aid = attribute_id
            old = await tx.fetchrow("SELECT * FROM df.user_attributes WHERE id=$1 FOR UPDATE", aid)
            if old is None or old["key"] != d.key:
                raise PolicyError("unknown attribute or immutable key")
            if (old["value_type"], old["multi"], old["source"]) != (
                d.value_type,
                d.multi,
                d.source,
            ):
                # Type/source migrations are intentionally explicit, not implicit
                # reinterpretations of old saved grants or user values.
                raise PolicyError("attribute type/source migration required")
        dept_map = (
            None
            if d.source != "dept_map"
            else json.dumps({str(k): list(v) for k, v in d.dept_map.items()}, allow_nan=False)
        )
        if attribute_id is None:
            await tx.execute(
                """INSERT INTO df.user_attributes
                   (id,tenant_id,key,label,value_type,multi,source,dept_map,inherit_down,
                    description,created_by,updated_by)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10,$11,$11)""",
                aid,
                tenant,
                d.key,
                d.label,
                d.value_type,
                d.multi,
                d.source,
                dept_map,
                d.inherit_down,
                d.description,
                user,
            )
        else:
            await tx.execute(
                """UPDATE df.user_attributes SET label=$2,dept_map=$3::jsonb,
                   inherit_down=$4,description=$5,updated_by=$6,updated_at=clock_timestamp()
                   WHERE id=$1""",
                aid,
                d.label,
                dept_map,
                d.inherit_down,
                d.description,
                user,
            )
        await _same_actor_value(
            tx, tenant, user, snap.principal.account_role, d.key, snap.principal.attrs.get(d.key)
        )
        await _bump(tx, tenant)
        await record(
            tx,
            tenant_id=tenant,
            action="attribute.create" if attribute_id is None else "attribute.update",
            actor=Actor("member", str(user)),
            target_type="user_attribute",
            target_id=str(aid),
            after={"key": d.key, "value_type": d.value_type, "source": d.source},
        )
        return aid


async def set_attribute_values(
    db: Database,
    tenant: UUID,
    user: UUID,
    attribute_id: UUID,
    values: Mapping[UUID, tuple[object, ...] | None],
) -> int:
    """Atomic batch for manual/import data. None removes the value, never sets JSON null."""
    if not 1 <= len(values) <= 1000:
        raise PolicyError("invalid attribute batch")
    async with db.in_tenant(tenant) as tx:
        snap, _features = await _context(tx, tenant, user)
        row = await tx.fetchrow(
            "SELECT * FROM df.user_attributes WHERE id=$1 FOR UPDATE", attribute_id
        )
        if row is None or row["source"] not in {"manual", "import"}:
            raise PolicyError("unknown or derived attribute")
        for target, raw in values.items():
            if not await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.org_members WHERE id=$1)",
                target,
            ):
                raise PolicyError("unknown member")
            if raw is not None:
                if not raw:
                    raise PolicyError("empty values must be removed explicitly")
                _validate_value(raw, row["value_type"], row["multi"])
        for target, raw in values.items():
            if raw is None:
                await tx.execute(
                    "DELETE FROM df.user_attribute_values WHERE attribute_id=$1 AND user_id=$2",
                    attribute_id,
                    target,
                )
            else:
                await tx.execute(
                    """INSERT INTO df.user_attribute_values
                        (tenant_id,attribute_id,user_id,value_list,source,updated_by)
                       VALUES($1,$2,$3,$4::jsonb,$5,$6)
                       ON CONFLICT(tenant_id,attribute_id,user_id) DO UPDATE
                        SET value_list=EXCLUDED.value_list,source=EXCLUDED.source,
                        orphaned_at=NULL,updated_by=EXCLUDED.updated_by,
                        updated_at=clock_timestamp()""",
                    tenant,
                    attribute_id,
                    target,
                    json.dumps(list(raw), allow_nan=False),
                    row["source"],
                    user,
                )
        key = row["key"]
        await _same_actor_value(
            tx, tenant, user, snap.principal.account_role, key, snap.principal.attrs.get(key)
        )
        version = await _bump(tx, tenant)
        # Audit affected member IDs and count, not the attribute's personal value.
        await record(
            tx,
            tenant_id=tenant,
            action="attribute.values_update",
            actor=Actor("member", str(user)),
            target_type="user_attribute",
            target_id=str(attribute_id),
            detail={"key": key, "count": len(values), "members": [str(x) for x in values]},
        )
        return version


async def delete_attribute(
    db: Database,
    tenant: UUID,
    user: UUID,
    attribute_id: UUID,
) -> int:
    async with db.in_tenant(tenant) as tx:
        snap, _features = await _context(tx, tenant, user)
        row = await tx.fetchrow(
            "SELECT key FROM df.user_attributes WHERE id=$1 FOR UPDATE", attribute_id
        )
        if row is None:
            raise PolicyError("unknown attribute")
        key = row["key"]
        if any(references_attribute(g.row_filter, key) for g in snap.grants):
            raise PolicyError("attribute_in_use")
        await tx.execute("DELETE FROM df.user_attributes WHERE id=$1", attribute_id)
        await _same_actor_value(
            tx, tenant, user, snap.principal.account_role, key, snap.principal.attrs.get(key)
        )
        version = await _bump(tx, tenant)
        await record(
            tx,
            tenant_id=tenant,
            action="attribute.delete",
            actor=Actor("member", str(user)),
            target_type="user_attribute",
            target_id=str(attribute_id),
            before={"key": key},
        )
        return version
