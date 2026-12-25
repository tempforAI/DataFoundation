"""Operator-only phase-one, file-scope administration (not a tenant web API).

All tenant rows and writes use the ordinary tenant transaction. Platform-wide
summary uses the existing enumerator and no additional RLS bypass. The caller
must be the explicitly invoked container administrator, not a web identity.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any
from uuid import UUID

from datafoundation.audit.oplog import Actor, record
from datafoundation.clock import Clock
from datafoundation.logs import redact_text
from datafoundation.store import Database
from datafoundation.tenancy.provision import resume_tenant, suspend_tenant


class OperatorError(Exception):
    """Fixed error category only: never reflect CLI supplied values."""


def operator_actor(operator: str | None, confirmed: bool) -> Actor:
    if not confirmed:
        raise OperatorError("confirmation_required")
    if not isinstance(operator, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._@-]{0,99}", operator
    ):
        raise OperatorError("operator_required")
    if redact_text(operator) != operator:
        raise OperatorError("operator_required")
    return Actor("operator", operator)


def file_quota(value: str | None, mode: str) -> int | None:
    if value == "unlimited" and mode == "single":
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        raise OperatorError("invalid_file_quota")
    parsed = int(value)
    if not 1 <= parsed < 2**63:
        raise OperatorError("invalid_file_quota")
    return parsed


async def list_tenants(db: Database) -> list[dict[str, Any]]:
    async with db.platform() as tx:
        rows = await tx.fetch("SELECT id,status,lake_enabled FROM df.list_tenants()")
    return [
        {"id": str(row["id"]), "status": row["status"], "lake_enabled": row["lake_enabled"]}
        for row in rows
    ]


async def show_tenant(db: Database, tenant: UUID) -> dict[str, Any]:
    async with db.in_tenant(tenant) as tx:
        row = await tx.fetchrow(
            """SELECT id,status,suspended_reason,lake_enabled,lake_quota_bytes,
                      lake_bytes_used,lake_table_limit,lake_table_count,
                      file_quota_bytes,file_bytes_used,usage_updated_at,policy_version
                 FROM df.tenants WHERE id=$1""",
            tenant,
        )
        if row is None:
            raise OperatorError("tenant_not_found")
    result = dict(row) | {"id": str(tenant)}
    if not row["lake_enabled"]:
        result.update(lake_bytes_used=None, lake_table_count=None)
    return result


async def set_file_quota(db: Database, tenant: UUID, value: int | None, actor: Actor) -> bool:
    if actor.kind != "operator" or (
        value is not None and (type(value) is not int or not 1 <= value < 2**63)
    ):
        raise OperatorError("invalid_file_quota")
    async with db.in_tenant(tenant) as tx:
        row = await tx.fetchrow(
            "SELECT file_quota_bytes FROM df.tenants WHERE id=$1 FOR UPDATE", tenant
        )
        if row is None:
            raise OperatorError("tenant_not_found")
        if row["file_quota_bytes"] == value:
            return False
        await tx.execute(
            "UPDATE df.tenants SET file_quota_bytes=$2,updated_at=clock_timestamp() WHERE id=$1",
            tenant,
            value,
        )
        await record(
            tx,
            tenant_id=tenant,
            actor=actor,
            action="tenant.quota",
            target_type="tenant",
            target_id=str(tenant),
            before={"file_quota_bytes": row["file_quota_bytes"]},
            after={"file_quota_bytes": value},
        )
    return True


async def suspend(db: Database, tenant: UUID, actor: Actor, clock: Clock) -> int:
    if actor.kind != "operator":
        raise OperatorError("operator_required")
    try:
        return await suspend_tenant(db, tenant, "operator", clock, actor=actor)
    except LookupError:
        raise OperatorError("tenant_not_found") from None


async def resume(db: Database, tenant: UUID, actor: Actor) -> None:
    if actor.kind != "operator":
        raise OperatorError("operator_required")
    if not await resume_tenant(db, tenant, actor=actor, operator_only=True):
        raise OperatorError("resume_not_eligible")


def _add_counts(counts: Counter[int], rows: list[Any]) -> None:
    for row in rows:
        counts[int(row["kek_id"])] += int(row["n"])


async def key_counts(db: Database) -> dict[str, Any]:
    """Count real encryption envelopes, not decryptions or proof of rotation.

    Read only the numerical KEK identifier and counts, never envelope bytes,
    AADs, keys, credential IDs or values. The currently unimplemented rotation
    command must not be inferred from counts labelled with a KEK id.
    """
    platform: Counter[int] = Counter()
    tenant_values: Counter[int] = Counter()
    master_values: Counter[int] = Counter()
    async with db.platform() as tx:
        _add_counts(
            platform,
            await tx.fetch("SELECT kek_id,count(*) AS n FROM df.platform_secrets GROUP BY kek_id"),
        )
        tenants = await tx.fetch("SELECT id FROM df.list_tenants()")
    for item in tenants:
        async with db.in_tenant(item["id"]) as tx:
            _add_counts(
                tenant_values,
                await tx.fetch(
                    "SELECT kek_id,count(*) AS n FROM df.sealed_secrets GROUP BY kek_id"
                ),
            )
            _add_counts(
                master_values,
                await tx.fetch(
                    """SELECT identity_material_kek_id AS kek_id,count(*) AS n
                         FROM df.master_sync_state WHERE identity_material_kek_id IS NOT NULL
                         GROUP BY identity_material_kek_id"""
                ),
            )
    total = platform + tenant_values + master_values
    return {
        "tenants_checked": len(tenants),
        "platform": dict(platform),
        "tenant_envelopes": dict(tenant_values),
        "master_identity_envelopes": dict(master_values),
        "by_kek_id": dict(total),
        "rotation_verified": False,
    }
