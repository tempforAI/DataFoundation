"""Pure control-supervisor resource and deadline tests; no real child launch."""

from __future__ import annotations

import socket
import threading
import time
from multiprocessing.process import BaseProcess
from typing import cast
from uuid import uuid4

import pytest

from datafoundation.engine import host_supervisor as sup
from datafoundation.engine.host_control import ControlProtocolError
from datafoundation.engine.host_plan import MIB, HostLayout, HostPoolPlan, HostResources


def plan() -> HostPoolPlan:
    layout = HostLayout(1)
    resources = HostResources(layout.slots()[0], 1, 512, 1280 * MIB)
    return HostPoolPlan(layout, (resources,), 512, 1024 * MIB, 1, 1)


class _Process:
    """A test-owned exact process substitute with explicit lifecycle witnesses."""

    def __init__(self, *, blocked_start: bool = False, stubborn: bool = False) -> None:
        self.started = threading.Event()
        self.allow_start = threading.Event()
        if not blocked_start:
            self.allow_start.set()
        self.stubborn = stubborn
        self.alive = False
        self.exitcode: int | None = None
        self.calls: list[str] = []

    def start(self) -> None:
        self.calls.append("start")
        self.started.set()
        assert self.allow_start.wait(2)
        self.alive = True

    def is_alive(self) -> bool:
        return self.alive

    def terminate(self) -> None:
        self.calls.append("terminate")
        if not self.stubborn:
            self.alive = False
            self.exitcode = -15

    def kill(self) -> None:
        self.calls.append("kill")
        if not self.stubborn:
            self.alive = False
            self.exitcode = -9

    def join(self, timeout: float) -> None:
        self.calls.append("join")
        assert timeout >= 0

    def close(self) -> None:
        assert not self.alive and self.exitcode is not None
        self.calls.append("close")


def _record(process: _Process) -> sup._Started:
    parent, child = socket.socketpair()
    parent.setblocking(False)
    return sup._Started(cast(BaseProcess, process), parent, child)


def test_partial_control_frame_deadline_and_invalid_length() -> None:
    parent, child = socket.socketpair()
    with parent, child:
        parent.setblocking(False)
        child.sendall(b"\x00\x00\x00\x08abc")
        with pytest.raises(TimeoutError):
            sup._receive(parent, time.monotonic() + 0.03)
    parent, child = socket.socketpair()
    with parent, child:
        parent.setblocking(False)
        child.sendall(b"\xff\xff\xff\xff")
        with pytest.raises(ControlProtocolError):
            sup._receive(parent, time.monotonic() + 0.1)


def test_start_deadline_never_releases_before_real_exit_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _Process(blocked_start=True)
    record = _record(process)
    monkeypatch.setattr(sup, "_START_SECONDS", 0.08)
    monkeypatch.setattr(sup, "_REAP_SECONDS", 0.08)
    monkeypatch.setattr(sup, "_launch", lambda generation: record)
    supervisor = sup.HostSupervisor(plan())
    tenant = uuid4()
    try:
        started = time.monotonic()
        with pytest.raises(sup.EngineRestarted, match="engine_restarted"):
            supervisor.ensure_control_host(tenant)
        assert time.monotonic() - started < 0.5
        assert process.started.is_set()
        assert supervisor.charged_native_mib == 512
        assert "join" not in process.calls
        with pytest.raises(sup.EngineRestarted):
            supervisor.ensure_control_host(tenant)
        assert process.calls.count("start") == 1
    finally:
        process.allow_start.set()
        deadline = time.monotonic() + 1
        while not supervisor.close() and time.monotonic() < deadline:
            time.sleep(0.01)
    assert supervisor.charged_native_mib == 0
    assert process.calls[-2:] == ["join", "close"]


def test_unconfirmed_exit_keeps_charge_and_rejects_new_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _Process(stubborn=True)
    record = _record(process)
    record.begin()
    assert record.started_before(time.monotonic() + 1)
    supervisor = sup.HostSupervisor(plan())
    slot = next(iter(supervisor._slots.values()))
    slot.record = record
    slot.generation = 1
    try:
        slot._invalidate()
        assert not supervisor.close()
        assert supervisor.charged_native_mib == 512
        assert "terminate" in process.calls and "kill" in process.calls
        assert "close" not in process.calls
        with pytest.raises(sup.EngineRestarted):
            supervisor.ensure_control_host(uuid4())
        assert slot.generation == 1
    finally:
        process.stubborn = False
        deadline = time.monotonic() + 1
        while not supervisor.close() and time.monotonic() < deadline:
            time.sleep(0.01)
    assert supervisor.charged_native_mib == 0
    assert process.calls[-2:] == ["join", "close"]


def test_backoff_is_exponential_and_bounded() -> None:
    slot = sup._Slot(plan().hosts[0])
    for expected in (1, 2, 4, 8, 16, 30, 30):
        before = time.monotonic()
        slot._backoff()
        assert before + expected <= slot.retry_at <= time.monotonic() + expected


def test_invalid_plan_and_handle_are_rejected() -> None:
    value = plan()
    bad = HostPoolPlan(value.layout, value.hosts * 2, 512, 1024 * MIB, 1, 1)
    with pytest.raises(ValueError):
        sup.HostSupervisor(bad)
    with pytest.raises(ValueError):
        sup.HostHandle(value.hosts[0].slot, 0)


def test_cancel_reply_deadline_invalidates_exact_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _Process(stubborn=True)
    parent, peer = socket.socketpair()
    parent.setblocking(False)
    # A separate own child-side reference remains open but silent. The fake
    # start thread closes its original child copy just as real startup does.
    child = peer.dup()
    record = sup._Started(cast(BaseProcess, process), parent, child)
    record.begin()
    assert record.started_before(time.monotonic() + 1)
    supervisor = sup.HostSupervisor(plan())
    slot = next(iter(supervisor._slots.values()))
    slot.record = record
    slot.generation = 1
    tenant = uuid4()
    handle = sup.HostHandle(slot.resources.slot, 1)
    monkeypatch.setattr(sup, "_CANCEL_SECONDS", 0.06)
    try:
        started = time.monotonic()
        with pytest.raises(sup.EngineRestarted):
            supervisor.cancel(handle, tenant, uuid4(), 7)
        assert time.monotonic() - started < 0.5
        assert record.failed and slot.retry_at >= started + 1
        assert supervisor.charged_native_mib == 512
        with pytest.raises(sup.EngineRestarted):
            supervisor.cancel(handle, tenant, uuid4(), 7)
    finally:
        peer.close()
        process.stubborn = False
        deadline = time.monotonic() + 1
        while not supervisor.close() and time.monotonic() < deadline:
            time.sleep(0.01)
    assert supervisor.charged_native_mib == 0


def test_cancel_without_actual_host_is_safe_503() -> None:
    value = plan()
    supervisor = sup.HostSupervisor(value)
    handle = sup.HostHandle(value.hosts[0].slot, 1)
    with pytest.raises(sup.EngineRestarted, match="engine_restarted"):
        supervisor.cancel(handle, uuid4(), uuid4(), 1)
    assert supervisor.charged_native_mib == 0
    assert supervisor.close()
