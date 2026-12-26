"""Actual fixed spawn control-host smoke; no DuckDB/query/Arrow functionality."""

from __future__ import annotations

import time
from uuid import UUID, uuid4

import pytest

from datafoundation.engine import host_supervisor as sup
from datafoundation.engine.host_control import AckStatus
from datafoundation.engine.host_plan import MIB, HostLayout, HostPoolPlan, HostResources

pytestmark = pytest.mark.live


def test_actual_two_control_hosts_crash_backoff_restart_and_cancel() -> None:
    layout = HostLayout(2)
    slots = layout.slots()
    plan = HostPoolPlan(
        layout,
        tuple(HostResources(slot, 1, 512, 1280 * MIB) for slot in slots),
        1024,
        2048 * MIB,
        2,
        1,
    )
    tenants = {layout.route(UUID(int=i)): UUID(int=i) for i in range(1, 100)}
    first, second = (tenants[slot] for slot in slots)
    supervisor = sup.HostSupervisor(plan)
    try:
        handle_a = supervisor.ensure_control_host(first)
        handle_b = supervisor.ensure_control_host(second)
        assert handle_a.slot != handle_b.slot
        assert supervisor.charged_native_mib == 1024
        assert supervisor.cancel(handle_a, first, uuid4(), 1) is AckStatus.NOT_FOUND
        with pytest.raises(sup.EngineRestarted):
            supervisor.cancel(handle_a, second, uuid4(), 1)
        # Only the exact actual process that this fixture-created supervisor
        # owns is stopped. Never signal an arbitrary PID or external process.
        record = supervisor._slots[handle_a.slot].record
        assert record is not None
        record.process.terminate()
        record.process.join(2)
        assert record.process.exitcode is not None
        failure = time.monotonic()
        with pytest.raises(sup.EngineRestarted, match="engine_restarted"):
            supervisor.ensure_control_host(first)
        assert supervisor._slots[handle_a.slot].retry_at >= failure + 1
        assert supervisor.ensure_control_host(second) == handle_b
        with pytest.raises(sup.EngineRestarted):
            supervisor.ensure_control_host(first)
        deadline = time.monotonic() + 3
        while True:
            try:
                handle_new = supervisor.ensure_control_host(first)
                break
            except sup.EngineRestarted:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        assert handle_new.generation == handle_a.generation + 1
        assert supervisor.charged_native_mib == 1024
        with pytest.raises(sup.EngineRestarted):
            supervisor.cancel(handle_a, first, uuid4(), 1)
        assert supervisor.cancel(handle_new, first, uuid4(), 1) is AckStatus.NOT_FOUND
    finally:
        deadline = time.monotonic() + 3
        while not supervisor.close() and time.monotonic() < deadline:
            time.sleep(0.05)
    assert supervisor.charged_native_mib == 0
