"""Pure routing/configuration tests; no runtime spawn or native engine."""

from uuid import UUID

import pytest

from datafoundation.config import Role, Settings, load_settings
from datafoundation.engine import host_plan
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.host_plan import MIB, HostLayout, HostSlot, plan_host_pool
from tests.support.env import base_env

A = UUID(int=1)
B = UUID("12345678-1234-5678-9abc-def012345678")
C = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")


def test_stable_uuid_hash_and_exclusive_routing() -> None:
    first = HostLayout(3)
    assert first.route(A) == HostSlot(shared_index=1)
    assert first.route(B) == HostSlot(shared_index=1)
    assert first.route(C) == HostSlot(shared_index=2)
    second = HostLayout(3, frozenset({B}))
    assert second.route(B) == HostSlot(exclusive_tenant=B)
    assert second.route(A) == first.route(A) and second.route(C) == first.route(C)
    assert second.slots()[-1] == HostSlot(exclusive_tenant=B)
    second.require_owns(second.route(B), B)
    with pytest.raises(EngineUnavailable, match="assignment mismatch"):
        second.require_owns(first.route(B), B)
    with pytest.raises(EngineUnavailable, match="assignment mismatch"):
        second.require_owns(second.route(B), A)


def test_layout_rejects_unbounded_or_invalid_values() -> None:
    for count in (0, 9, True):
        with pytest.raises(ValueError):
            HostLayout(count)
    with pytest.raises(ValueError):
        HostLayout(1, frozenset(UUID(int=i) for i in range(1, 10)))
    with pytest.raises(ValueError):
        HostLayout(1, frozenset({UUID(int=0)}))
    with pytest.raises(ValueError):
        HostSlot()
    with pytest.raises(ValueError):
        HostSlot(shared_index=1, exclusive_tenant=A)
    with pytest.raises(ValueError):
        HostLayout(2).route(UUID(int=0))


def settings(**overrides: str) -> Settings:
    return load_settings(base_env(**({"DF_TIER": "2"} | overrides)), Role.SERVER)


def test_pool_total_budget_not_multiplied_by_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_plan, "measured_memory_limit_bytes", lambda: 8 * 1024 * MIB)
    cfg = settings(DF_ENGINE_MEMORY_BUDGET="4GiB", DF_ENGINE_HOSTS="2")
    plan = plan_host_pool(cfg, frozenset({B}))
    assert plan.reserved_instances == 8
    assert plan.reserved_native_mib == plan.engine_budget_mib == 4096
    assert [h.max_instances for h in plan.hosts] == [4, 3, 1]
    assert [h.native_memory_mib for h in plan.hosts] == [2048, 1536, 512]
    assert plan.hosts[2].proposed_rlimit_as_bytes == (768 + 512) * MIB
    assert plan.hosts[2].slot.exclusive_tenant == B
    limited = plan_host_pool(settings(DF_ENGINE_MEMORY_BUDGET="4GiB", DF_ENGINE_MAX_INSTANCES="3"))
    assert limited.reserved_instances == 3 and limited.reserved_native_mib == 1536


def test_pool_missing_measurement_and_budget_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_plan, "measured_memory_limit_bytes", lambda: None)
    with pytest.raises(EngineUnavailable, match="actual container"):
        plan_host_pool(settings())
    monkeypatch.setattr(host_plan, "measured_memory_limit_bytes", lambda: 1024 * MIB)
    # Actual default 60% holds one 512MiB instance, not two hosts.
    with pytest.raises(EngineUnavailable, match="insufficient"):
        plan_host_pool(settings())
    with pytest.raises(EngineUnavailable, match="total engine"):
        plan_host_pool(settings(DF_ENGINE_MEMORY_BUDGET="1GiB", DF_ENGINE_HOSTS="1"))
    plan = plan_host_pool(settings(DF_ENGINE_HOSTS="1"))
    assert plan.engine_budget_mib == 614 and plan.reserved_native_mib == 512
    with pytest.raises(EngineUnavailable, match="phase two"):
        plan_host_pool(load_settings(base_env(), Role.SERVER))
