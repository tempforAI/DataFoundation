"""Local SaaS operator rule management, not a tenant web capability.

The same runtime egress policy still verifies every DNS result and target at
connection time. Creation neither probes the target nor overrides a protected
address. Changes use the ordinary tenant row lock, RLS and mandatory audit.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal
from uuid import UUID

from datafoundation.audit.oplog import Actor, record
from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.config import Settings
from datafoundation.connect.egress import EgressDenied, IPNetwork, policy_from_settings
from datafoundation.connect.source import normalize_host
from datafoundation.logs import redact_text
from datafoundation.store import Database, Tx
from datafoundation.tenancy.admin_ops import OperatorError

Kind = Literal["allow", "restrict"]
_ALWAYS_DENIED = tuple(
    ipaddress.ip_network(value)
    for value in (
        "0.0.0.0/8",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "224.0.0.0/4",
        "100.100.100.200/32",
        "::/128",
        "::1/128",
        "fe80::/10",
        "ff00::/8",
        "fd00:ec2::254/128",
        "::ffff:0:0/96",
        "2002::/16",
        "2001::/32",
    )
)


@dataclass(frozen=True)
class Candidate:
    kind: Kind
    host: str | None
    network: IPNetwork | None
    note: str
    expires_at: datetime | None


def _protected_network(network: IPNetwork, protected: set[str]) -> bool:
    for bad in _ALWAYS_DENIED:
        if network.version == bad.version and network.overlaps(bad):
            return True
    for host in protected:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            continue
        if address.version == network.version and address in network:
            return True
    return False


def candidate(
    settings: Settings,
    clock: Clock,
    *,
    kind: Kind,
    target: str,
    note: str | None,
    expires: str | None,
) -> Candidate:
    if settings.deploy_mode != "saas" or kind not in ("allow", "restrict"):
        raise OperatorError("egress_platform_only")
    if note is not None and (
        not isinstance(note, str)
        or not 1 <= len(note) <= 200
        or note != note.strip()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in note)
        or redact_text(note) != note
    ):
        raise OperatorError("invalid_rule_note")
    if kind == "allow" and (not note or not expires):
        raise OperatorError("rule_note_expiry_required")
    expiry: datetime | None = None
    if expires is not None:
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", expires):
                raise ValueError
            when = date.fromisoformat(expires)
            expiry = datetime(when.year, when.month, when.day, tzinfo=UTC)
            if expiry <= clock.now():
                raise ValueError
        except (TypeError, ValueError):
            raise OperatorError("invalid_rule_expiry") from None
    try:
        policy = policy_from_settings(settings)
        protected = {
            normalize_host(host)
            for host, _ in (*policy.protected_endpoints, *settings.service_egress_denials())
        }
        host = None
        network = None
        if "/" in target:
            # An explicit CIDR must not be widened by silently dropping host bits.
            network = ipaddress.ip_network(target, strict=True)
            if kind == "allow" and _protected_network(network, protected):
                raise ValueError
        else:
            host = normalize_host(target)
            if kind == "allow":
                if host in protected or host in {"localhost", "localhost.localdomain"}:
                    raise ValueError
                try:
                    ip = ipaddress.ip_address(host)
                except ValueError:
                    pass
                else:
                    if _protected_network(ipaddress.ip_network(str(ip)), protected):
                        raise ValueError
    except (EgressDenied, TypeError, ValueError):
        raise OperatorError("egress_target_refused") from None
    return Candidate(kind, host, network, note or "", expiry)


def _allow_admin(settings: Settings, actor: Actor | None = None) -> None:
    if settings.deploy_mode != "saas" or (actor is not None and actor.kind != "operator"):
        raise OperatorError("egress_platform_only")


async def list_rules(db: Database, settings: Settings, tenant: UUID) -> list[dict[str, Any]]:
    _allow_admin(settings)
    async with db.in_tenant(tenant) as tx:
        if not await tx.fetchval("SELECT true FROM df.tenants WHERE id=$1", tenant):
            raise OperatorError("tenant_not_found")
        rows = await tx.fetch(
            """SELECT id,kind,host,cidr::text AS cidr,note,expires_at,created_at,created_by,
                      expires_at IS NULL OR expires_at>clock_timestamp() AS active
                 FROM df.tenant_egress_rules ORDER BY created_at,id"""
        )
    return [dict(row) for row in rows]


async def _lock_tenant(tx: Tx, tenant: UUID) -> None:
    if await tx.fetchval("SELECT true FROM df.tenants WHERE id=$1 FOR UPDATE", tenant) is not True:
        raise OperatorError("tenant_not_found")


async def _version(tx: Tx, tenant: UUID) -> None:
    await tx.execute(
        "UPDATE df.tenants SET policy_version=policy_version+1,"
        "updated_at=clock_timestamp() WHERE id=$1",
        tenant,
    )


async def add_rule(
    db: Database, settings: Settings, tenant: UUID, actor: Actor, item: Candidate
) -> UUID:
    _allow_admin(settings, actor)
    checked = candidate(
        settings,
        SYSTEM_CLOCK,
        kind=item.kind,
        target=item.host or str(item.network),
        note=item.note or None,
        expires=item.expires_at.date().isoformat() if item.expires_at else None,
    )
    if item != checked:
        raise OperatorError("egress_target_refused")
    async with db.in_tenant(tenant) as tx:
        await _lock_tenant(tx, tenant)
        if item.expires_at is not None and await tx.fetchval(
            "SELECT $1::timestamptz<=clock_timestamp()", item.expires_at
        ):
            raise OperatorError("invalid_rule_expiry")
        cidr = str(item.network) if item.network is not None else None
        exists = await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.tenant_egress_rules WHERE kind=$1
                 AND host IS NOT DISTINCT FROM $2::text
                 AND cidr IS NOT DISTINCT FROM $3::text::cidr)""",
            item.kind,
            item.host,
            cidr,
        )
        if exists:
            raise OperatorError("rule_already_exists")
        if int(await tx.fetchval("SELECT count(*) FROM df.tenant_egress_rules")) >= 1000:
            raise OperatorError("rule_limit_reached")
        rule_id = await tx.fetchval(
            """INSERT INTO df.tenant_egress_rules
                 (tenant_id,kind,host,cidr,note,expires_at,created_by)
                 VALUES($1,$2,$3,$4::text::cidr,$5,$6,$7) RETURNING id""",
            tenant,
            item.kind,
            item.host,
            cidr,
            item.note,
            item.expires_at,
            actor.id,
        )
        if not isinstance(rule_id, UUID):
            raise OperatorError("rule_write_failed")
        # Full endpoints and notes are visible to the platform operator only,
        # not tenant audit projection; retain genuine rule id/kind and expiry.
        await record(
            tx,
            tenant_id=tenant,
            action="egress.rule_add",
            actor=actor,
            target_type="egress_rule",
            target_id=str(rule_id),
            after={
                "kind": item.kind,
                "target_kind": "host" if item.host else "cidr",
                "expires_at": item.expires_at,
            },
        )
        await _version(tx, tenant)
    return rule_id


async def remove_rule(
    db: Database, settings: Settings, tenant: UUID, actor: Actor, rule_id: UUID
) -> None:
    _allow_admin(settings, actor)
    async with db.in_tenant(tenant) as tx:
        await _lock_tenant(tx, tenant)
        row = await tx.fetchrow(
            "DELETE FROM df.tenant_egress_rules WHERE id=$1 RETURNING kind,expires_at", rule_id
        )
        if row is None:
            raise OperatorError("rule_not_found")
        await record(
            tx,
            tenant_id=tenant,
            action="egress.rule_remove",
            actor=actor,
            target_type="egress_rule",
            target_id=str(rule_id),
            before=dict(row),
        )
        await _version(tx, tenant)
