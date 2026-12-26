"""Private parent-side plan binding, not a public route or execution entrypoint.

Call only after the real QueryService admission, active identity, policy
snapshot, catalog selection, rewrite and existing output verification.
This module deliberately does not call the engine or send the packet.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from datafoundation.engine.host_control import ExecuteRef
from datafoundation.engine.host_plan import HostLayout, HostSlot
from datafoundation.engine.host_query_plan import (
    MAX_FILES,
    MAX_PARAMETERS,
    MAX_VISIBLE,
    FileRef,
    PlanProtocolError,
    QueryPlan,
    Scalar,
    VisibleRef,
    encode_plan,
)
from datafoundation.gateway.registry import MountedCatalog, TrustedCatalogRegistry
from datafoundation.gateway.rewrite import Rewritten
from datafoundation.policy.decision import PolicyPrincipal


@dataclass(frozen=True)
class ParentQueryBinding:
    """Parent-only correlation and output facts; not a credential or token."""

    plan: QueryPlan = field(repr=False)
    catalog: MountedCatalog = field(repr=False)
    output_masks: tuple[bool, ...] = field(repr=False)
    packet: bytes = field(repr=False)


def bind_rewritten(
    rewritten: Rewritten,
    principal: PolicyPrincipal,
    registry: TrustedCatalogRegistry,
    mounted: MountedCatalog,
    *,
    reference: ExecuteRef,
    layout: HostLayout,
    slot: HostSlot,
    host_generation: int,
    timeout_s: int,
    max_result_bytes: int,
) -> ParentQueryBinding:
    """Freeze the exact already-authorized file-backed query.

    The caller must still prove the request's one-shot admission, live host
    ownership/generation and current policy/session/registry before dispatch.
    It must recheck those and audit before output publication. The dataclass
    inputs themselves are not proof of authorization.
    """
    if (
        type(rewritten) is not Rewritten
        or type(principal) is not PolicyPrincipal
        or type(mounted) is not MountedCatalog
        or type(reference) is not ExecuteRef
        or reference.tenant_id != principal.tenant_id
        or mounted.generation != reference.generation
        or principal.kind != "member"
        or principal.channel not in {"web", "sql", "agent"}
        or not registry.current(reference.tenant_id, mounted.generation)
        or registry.snapshot(reference.tenant_id) != mounted
        or not 1 <= len(rewritten.datasets) <= MAX_FILES
        or len(rewritten.parameters) > MAX_PARAMETERS
        or len(rewritten.visible_relations) > MAX_VISIBLE
        or len(set(rewritten.datasets)) != len(rewritten.datasets)
    ):
        raise PlanProtocolError()
    layout.require_owns(slot, reference.tenant_id)
    # Never weaken the currently admitted per-channel limits.
    if principal.channel == "agent" and (
        rewritten.max_rows > 200 or timeout_s > 10 or max_result_bytes > 256 * 1024
    ):
        raise PlanProtocolError()
    if principal.channel == "web" and rewritten.max_rows > 20:
        raise PlanProtocolError()
    files: list[FileRef] = []
    for key in rewritten.datasets:
        item = mounted.entries.get(key)
        if item is None or item.file is None or item.postgres is not None:
            raise PlanProtocolError()
        binding = item.file
        dataset = item.entry.dataset
        if (
            dataset.tenant_id != reference.tenant_id
            or binding.tenant != reference.tenant_id
            or binding.dataset_id != dataset.id
            or item.entry.physical != ("temp", "main", binding.name)
        ):
            raise PlanProtocolError()
        identity = binding.identity
        files.append(
            FileRef(
                binding.dataset_id,
                binding.source,
                binding.version,
                binding.dataset_name,
                identity.device,
                identity.inode,
                identity.size,
                identity.mtime_ns,
                identity.ctime_ns,
            )
        )
    params: list[tuple[str, Scalar]] = []
    for index in range(len(rewritten.parameters)):
        name = f"df_p_{index}"
        if name not in rewritten.parameters:
            raise PlanProtocolError()
        value = rewritten.parameters[name]
        if type(value) not in {str, int, Decimal}:
            raise PlanProtocolError()
        if isinstance(value, (str, int, Decimal)):
            params.append((name, value))
        else:
            raise PlanProtocolError()
    plan = QueryPlan(
        reference,
        slot,
        host_generation,
        principal.authz_version,
        principal.policy_version,
        rewritten.sql,
        tuple(params),
        tuple(files),
        tuple(VisibleRef(v.name, v.keys) for v in rewritten.visible_relations),
        rewritten.max_rows,
        timeout_s,
        max_result_bytes,
    )
    packet = encode_plan(plan)
    return ParentQueryBinding(plan, mounted, rewritten.output_masks, packet)
