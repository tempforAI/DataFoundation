"""Pure phase-two host routing and conservative configured resource planning.

This is not an engine runtime, process launcher, or claim that a process RSS
or RLIMIT_AS has been measured. No existing phase-one registry is changed.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from uuid import UUID

from datafoundation.config import Role, Settings
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.resources import measured_memory_limit_bytes

MIB = 1024 * 1024
INSTANCE_MEMORY_MIB = 512  # Existing snapshot default; no new env setting.
MAX_SHARED_HOSTS = 8  # DF_ENGINE_HOSTS contract.
# Conservative first-atom bound on extra dedicated processes. A deployed
# exclusive-tenant config schema and measured host overhead remain unimplemented.
MAX_EXCLUSIVE_HOSTS = 8
_HASH_VERSION = b"df-engine-host-route-v1\0"


def _tenant(value: object) -> bool:
    return type(value) is UUID and value.int != 0


@dataclass(frozen=True)
class HostSlot:
    shared_index: int | None = None
    exclusive_tenant: UUID | None = None

    def __post_init__(self) -> None:
        shared = self.shared_index
        if shared is not None:
            if type(shared) is not int or not 0 <= shared < MAX_SHARED_HOSTS:
                raise ValueError("invalid engine host slot")
            if self.exclusive_tenant is not None:
                raise ValueError("invalid engine host slot")
        elif not _tenant(self.exclusive_tenant):
            raise ValueError("invalid engine host slot")


@dataclass(frozen=True)
class HostLayout:
    shared_hosts: int
    exclusive_tenants: frozenset[UUID] = frozenset()

    def __post_init__(self) -> None:
        if (
            type(self.shared_hosts) is not int
            or not 1 <= self.shared_hosts <= MAX_SHARED_HOSTS
            or type(self.exclusive_tenants) is not frozenset
            or len(self.exclusive_tenants) > MAX_EXCLUSIVE_HOSTS
            or any(not _tenant(tenant) for tenant in self.exclusive_tenants)
        ):
            raise ValueError("invalid engine host layout")

    def slots(self) -> tuple[HostSlot, ...]:
        return tuple(HostSlot(shared_index=i) for i in range(self.shared_hosts)) + tuple(
            HostSlot(exclusive_tenant=tenant)
            for tenant in sorted(self.exclusive_tenants, key=lambda item: item.bytes)
        )

    def route(self, tenant: UUID) -> HostSlot:
        if not _tenant(tenant):
            raise ValueError("invalid engine host tenant")
        if tenant in self.exclusive_tenants:
            return HostSlot(exclusive_tenant=tenant)
        # Explicit fixed algorithm, independent of PYTHONHASHSEED, machine
        # byte order and process restart. The configured shared count is fixed
        # for a layout generation; resizing needs future drain/remap logic.
        digest = hashlib.sha256(_HASH_VERSION + tenant.bytes).digest()
        return HostSlot(shared_index=int.from_bytes(digest, "big") % self.shared_hosts)

    def require_owns(self, slot: HostSlot, tenant: UUID) -> None:
        if type(slot) is not HostSlot or slot != self.route(tenant):
            raise EngineUnavailable("engine host assignment mismatch")


@dataclass(frozen=True)
class HostResources:
    slot: HostSlot
    max_instances: int
    native_memory_mib: int
    # 08 §2.8 proposed only; address-space limit is not RSS capacity and
    # applying setrlimit or claiming enforcement here would be false.
    proposed_rlimit_as_bytes: int


@dataclass(frozen=True)
class HostPoolPlan:
    layout: HostLayout
    hosts: tuple[HostResources, ...]
    engine_budget_mib: int
    container_limit_bytes: int
    configured_max_instances: int
    tenant_concurrency: int

    @property
    def reserved_instances(self) -> int:
        return sum(host.max_instances for host in self.hosts)

    @property
    def reserved_native_mib(self) -> int:
        return sum(host.native_memory_mib for host in self.hosts)


def _plan(
    settings: Settings, exclusive_tenants: frozenset[UUID], container_limit_bytes: int | None
) -> HostPoolPlan:
    """Pure calculation from an actual measured limit, separable for tests."""
    if settings.role is not Role.SERVER or settings.tier != 2:
        raise EngineUnavailable("phase two server host plan required")
    if type(container_limit_bytes) is not int or not MIB <= container_limit_bytes < 2**60:
        raise EngineUnavailable("actual container memory limit required")
    try:
        layout = HostLayout(settings.engine_hosts, exclusive_tenants)
    except ValueError:
        raise EngineUnavailable("invalid engine host layout") from None
    instances, concurrency = settings.engine_max_instances, settings.engine_tenant_concurrency
    if (
        type(instances) is not int
        or not 1 <= instances <= 200
        or type(concurrency) is not int
        or not 1 <= concurrency <= 16
    ):
        raise EngineUnavailable("invalid engine host settings")
    budget = settings.engine_memory_budget
    if budget is None:
        budget = (container_limit_bytes * 60 // 100) // MIB
    if type(budget) is not int or budget < 1 or budget * MIB * 5 > container_limit_bytes * 4:
        raise EngineUnavailable("invalid total engine memory budget")

    # The existing budget is the global sum of *alive instance* memory limits,
    # not a per-host budget. Never multiply the configured allowance by hosts.
    # Exclusive slots get one instance each; shared capacities are deterministic.
    total = min(instances, budget // INSTANCE_MEMORY_MIB)
    shared_capacity = total - len(layout.exclusive_tenants)
    if shared_capacity < layout.shared_hosts:
        raise EngineUnavailable("insufficient engine host budget")
    quotient, remainder = divmod(shared_capacity, layout.shared_hosts)
    hosts: list[HostResources] = []
    for slot in layout.slots():
        index = slot.shared_index
        capacity = 1 if index is None else quotient + int(index < remainder)
        native = capacity * INSTANCE_MEMORY_MIB
        hosts.append(
            HostResources(
                slot,
                capacity,
                native,
                native * MIB * 3 // 2 + 512 * MIB,
            )
        )
    plan = HostPoolPlan(layout, tuple(hosts), budget, container_limit_bytes, instances, concurrency)
    if plan.reserved_instances > instances or plan.reserved_native_mib > budget:
        raise EngineUnavailable("engine host allocation exceeds total budget")
    return plan


def plan_host_pool(
    settings: Settings, exclusive_tenants: frozenset[UUID] = frozenset()
) -> HostPoolPlan:
    """Only actual complete-hierarchy cgroup measurement can admit planning."""
    return _plan(settings, exclusive_tenants, measured_memory_limit_bytes())
