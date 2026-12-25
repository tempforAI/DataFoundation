"""Phase-two trusted control-host lifecycle; intentionally not a query engine.

Only one fixed spawn target is used, with parent-created local socket pairs.
Application startup does not register this component. A READY health reply
means only that the control loop is responsive, not that DuckDB, Arrow, tenant
mounts, RLIMIT_AS or actual query execution have been implemented.
"""

from __future__ import annotations

import multiprocessing
import select
import socket
import threading
import time
from dataclasses import dataclass
from multiprocessing.process import BaseProcess
from uuid import UUID, uuid4

from .host_control import (
    HEADER_BYTES,
    MAX_GENERATION,
    AckStatus,
    CancelQuery,
    CloseTenant,
    ControlAck,
    ControlProtocolError,
    ExecuteRef,
    HealthCheck,
    HealthReply,
    HostControl,
    HostState,
    Operation,
    ParentControl,
    decode_host,
    decode_parent,
    encode_host,
    encode_parent,
    frame_payload_size,
)
from .host_plan import INSTANCE_MEMORY_MIB, MIB, HostPoolPlan, HostResources, HostSlot

_START_SECONDS = 3.0
_HEALTH_SECONDS = 1.0
_CANCEL_SECONDS = 1.0
_REAP_SECONDS = 1.0
_MAX_BACKOFF = 30.0


class EngineRestarted(RuntimeError):
    """Public-safe future mapping; there is no HTTP registration here."""

    code = "engine_restarted"
    status = 503

    def __init__(self) -> None:
        super().__init__(self.code)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    return remaining


def _wait_io(sock: socket.socket, *, read: bool, deadline: float) -> None:
    readers, writers, _ = select.select(
        [sock] if read else [], [] if read else [sock], [], _remaining(deadline)
    )
    if not readers and not writers:
        raise TimeoutError()


def _send(sock: socket.socket, frame: bytes, deadline: float) -> None:
    view = memoryview(frame)
    while view:
        _wait_io(sock, read=False, deadline=deadline)
        try:
            sent = sock.send(view)
        except BlockingIOError:
            continue
        if sent <= 0:
            raise EOFError()
        view = view[sent:]


def _read(sock: socket.socket, size: int, deadline: float) -> bytes:
    result = bytearray()
    while len(result) < size:
        _wait_io(sock, read=True, deadline=deadline)
        try:
            part = sock.recv(size - len(result))
        except BlockingIOError:
            continue
        if not part:
            raise EOFError()
        result.extend(part)
    return bytes(result)


def _receive(sock: socket.socket, deadline: float) -> bytes:
    header = _read(sock, HEADER_BYTES, deadline)
    return header + _read(sock, frame_payload_size(header), deadline)


def _child_read(sock: socket.socket, count: int) -> bytes:
    result = bytearray()
    while len(result) < count:
        part = sock.recv(count - len(result))
        if not part:
            raise EOFError()
        result.extend(part)
    return bytes(result)


def _control_host(channel: socket.socket, generation: int) -> None:
    """The sole trusted spawn target; no arbitrary callable or query execution.

    Spawn serializes only the parent's own bootstrap metadata/socket handle.
    The live control channel uses bounded bytes, never pickle/recv().
    """
    with channel:
        channel.setblocking(True)
        while True:
            try:
                header = _child_read(channel, HEADER_BYTES)
                body = _child_read(channel, frame_payload_size(header))
                message = decode_parent(header + body)
                reply: HostControl
                if isinstance(message, HealthCheck):
                    reply = HealthReply(message.request_id, generation, HostState.READY, 0)
                elif isinstance(message, CancelQuery):
                    # No native query exists. Do not claim it was interrupted.
                    reply = ControlAck(message.request_id, Operation.CANCEL, AckStatus.NOT_FOUND)
                elif isinstance(message, ExecuteRef):
                    reply = ControlAck(message.request_id, Operation.EXECUTE, AckStatus.REJECTED)
                elif isinstance(message, CloseTenant):
                    reply = ControlAck(message.request_id, Operation.CLOSE, AckStatus.NOT_FOUND)
                else:
                    return
                channel.sendall(encode_host(reply))
            except (OSError, EOFError, ControlProtocolError):
                return


@dataclass(frozen=True)
class HostHandle:
    """Identity of a control-loop generation, not execution authorization."""

    slot: HostSlot
    generation: int

    def __post_init__(self) -> None:
        if (
            type(self.slot) is not HostSlot
            or type(self.generation) is not int
            or not (1 <= self.generation <= MAX_GENERATION)
        ):
            raise ValueError("invalid engine host handle")


@dataclass
class _Started:
    process: BaseProcess
    parent: socket.socket
    child: socket.socket
    thread: threading.Thread | None = None
    start_done: threading.Event | None = None
    start_ok: bool = False
    failed: bool = False
    reaper: threading.Thread | None = None
    reaped: bool = False

    def begin(self) -> None:
        self.start_done = threading.Event()

        def start() -> None:
            try:
                self.process.start()
                self.start_ok = True
            except BaseException:
                # A start exception does not prove that no OS process exists.
                # Retain the charge if the child cannot later be identified.
                self.start_ok = False
            finally:
                try:
                    self.child.close()
                finally:
                    event = self.start_done
                    if event is not None:
                        event.set()

        self.thread = threading.Thread(target=start, name="df-engine-host-start", daemon=True)
        self.thread.start()

    def started_before(self, deadline: float) -> bool:
        event, thread = self.start_done, self.thread
        if event is None or thread is None:
            return False
        try:
            if not event.wait(_remaining(deadline)):
                return False
            thread.join(_remaining(deadline))
            return not thread.is_alive() and self.start_ok
        except (TimeoutError, RuntimeError):
            return False

    def close_parent(self) -> None:
        try:
            self.parent.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.parent.close()
        except OSError:
            pass

    def _reap_process(self) -> bool:
        """Only the exact created Process object, never a PID or process group."""
        # This runs only in the one isolated reaper thread. If startup
        # eventually returns after the request deadline, do not leave a late
        # child unreaped just because no further request touches this slot.
        event, starter = self.start_done, self.thread
        if event is None or starter is None:
            return False
        try:
            event.wait()
            starter.join()
            if starter.is_alive() or not self.start_ok:
                return False
            deadline = time.monotonic() + _REAP_SECONDS
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(_remaining(deadline))
            if self.process.is_alive():
                # Terminate may be ignored. On this exact Process object only.
                self.process.kill()
                self.process.join(_REAP_SECONDS)
            if self.process.is_alive():
                return False
            self.process.join(_REAP_SECONDS)
            if self.process.exitcode is None or self.process.is_alive():
                return False
            self.process.close()
            return True
        except (OSError, RuntimeError, AssertionError, ValueError, TimeoutError):
            return False

    def schedule_reap(self) -> None:
        # No caller waits past its control deadline for native cleanup. A
        # wedged start, signal or join keeps this slot charged and isolated.
        if self.reaped or (self.reaper is not None and self.reaper.is_alive()):
            return
        if self.reaper is not None:
            self.reaper.join(0)

        def reap() -> None:
            self.reaped = self._reap_process()

        try:
            self.reaper = threading.Thread(target=reap, name="df-engine-host-reap", daemon=True)
            self.reaper.start()
        except (RuntimeError, OSError):
            self.reaper = None

    def reaped_before(self, timeout: float) -> bool:
        self.schedule_reap()
        thread = self.reaper
        if thread is None:
            return False
        thread.join(timeout)
        return self.reaped and not thread.is_alive()


def _launch(generation: int) -> _Started:
    parent, child = socket.socketpair()
    try:
        parent.setblocking(False)
        process = multiprocessing.get_context("spawn").Process(
            target=_control_host,
            args=(child, generation),
            name="df-engine-control-host",
            daemon=True,
        )
        return _Started(process, parent, child)
    except BaseException:
        parent.close()
        child.close()
        raise


class _Slot:
    def __init__(self, resources: HostResources) -> None:
        self.resources = resources
        self.lock = threading.Lock()
        self.generation = 0
        self.record: _Started | None = None
        self.failures = 0
        self.retry_at = 0.0
        self.ready_since: float | None = None

    def _backoff(self) -> None:
        self.ready_since = None
        self.failures = min(self.failures + 1, 6)
        delay = min(float(2 ** (self.failures - 1)), _MAX_BACKOFF)
        self.retry_at = time.monotonic() + delay

    def _reap(self, timeout: float = 0.0) -> bool:
        record = self.record
        if record is None:
            return True
        if not record.failed or not record.reaped_before(timeout):
            return False
        # The reaper thread itself must have exited after the actual Process
        # join, exitcode, !is_alive and close. Unknown state never refunds.
        self.record = None
        return True

    def _invalidate(self) -> None:
        record = self.record
        if record is not None and not record.failed:
            record.failed = True
            record.close_parent()
            self._backoff()
        elif record is None:
            self._backoff()
        self._reap()

    def _request(self, message: ParentControl, deadline: float) -> HostControl:
        record = self.record
        if record is None or record.failed:
            raise EngineRestarted()
        try:
            if not record.process.is_alive():
                raise EOFError()
            _send(record.parent, encode_parent(message), deadline)
            reply = decode_host(_receive(record.parent, deadline))
            if reply.request_id != message.request_id or not record.process.is_alive():
                raise ControlProtocolError()
            return reply
        except (OSError, EOFError, ControlProtocolError, ValueError, TimeoutError, AssertionError):
            self._invalidate()
            raise EngineRestarted() from None

    def _health(self, deadline: float) -> HostHandle:
        reply = self._request(HealthCheck(uuid4()), deadline)
        if (
            not isinstance(reply, HealthReply)
            or reply.host_generation != self.generation
            or reply.state is not HostState.READY
            or reply.active_queries != 0
        ):
            self._invalidate()
            raise EngineRestarted()
        now = time.monotonic()
        if self.ready_since is None:
            self.ready_since = now
        elif now - self.ready_since >= _MAX_BACKOFF:
            # Reset only after a subsequently observed stable control host.
            self.failures = 0
        return HostHandle(self.resources.slot, self.generation)

    def ensure(self, closed: threading.Event) -> HostHandle:
        deadline = time.monotonic() + _START_SECONDS
        if not self.lock.acquire(timeout=_START_SECONDS):
            raise EngineRestarted()
        try:
            if closed.is_set():
                raise EngineRestarted()
            if self.record is not None and not self.record.failed:
                return self._health(min(deadline, time.monotonic() + _HEALTH_SECONDS))
            if not self._reap() or time.monotonic() < self.retry_at:
                raise EngineRestarted()
            if self.generation >= MAX_GENERATION:
                raise EngineRestarted()
            self.generation += 1
            record: _Started | None = None
            try:
                _remaining(deadline)
                record = _launch(self.generation)
                # Charge before native process creation begins.
                self.record = record
                record.begin()
                if not record.started_before(deadline):
                    raise TimeoutError()
                # No automatic restart if a service shutdown superseded start.
                if closed.is_set():
                    raise EngineRestarted()
                ready = self._health(deadline)
            except (OSError, EOFError, RuntimeError, ValueError, TimeoutError):
                if record is None or not record.failed:
                    self._invalidate()
                raise EngineRestarted() from None
            return ready
        finally:
            self.lock.release()

    def cancel(
        self,
        handle: HostHandle,
        tenant_id: UUID,
        query_id: UUID,
        tenant_generation: int,
        closed: threading.Event,
    ) -> AckStatus:
        deadline = time.monotonic() + _CANCEL_SECONDS
        if not self.lock.acquire(timeout=_CANCEL_SECONDS):
            raise EngineRestarted()
        try:
            if (
                closed.is_set()
                or self.record is None
                or self.record.failed
                or handle.slot != self.resources.slot
                or handle.generation != self.generation
            ):
                raise EngineRestarted()
            message = CancelQuery(uuid4(), tenant_id, query_id, tenant_generation)
            reply = self._request(message, deadline)
            if (
                not isinstance(reply, ControlAck)
                or reply.operation is not Operation.CANCEL
                or reply.status is not AckStatus.NOT_FOUND
            ):
                self._invalidate()
                raise EngineRestarted()
            return reply.status
        finally:
            self.lock.release()

    def shutdown(self) -> bool:
        if not self.lock.acquire(timeout=_REAP_SECONDS):
            return False
        try:
            if self.record is None:
                return True
            self._invalidate()
            return self._reap(_REAP_SECONDS)
        finally:
            self.lock.release()


def _validate_plan(plan: HostPoolPlan) -> None:
    if (
        type(plan) is not HostPoolPlan
        or type(plan.hosts) is not tuple
        or not plan.hosts
        or type(plan.configured_max_instances) is not int
        or not 1 <= plan.configured_max_instances <= 200
        or type(plan.engine_budget_mib) is not int
        or plan.engine_budget_mib < 1
        or type(plan.container_limit_bytes) is not int
        or not MIB <= plan.container_limit_bytes < 2**60
        or any(type(host) is not HostResources for host in plan.hosts)
    ):
        raise ValueError("invalid engine host plan")
    if tuple(host.slot for host in plan.hosts) != plan.layout.slots():
        raise ValueError("invalid engine host allocation")
    if (
        plan.reserved_instances > plan.configured_max_instances
        or plan.reserved_native_mib > plan.engine_budget_mib
        or plan.engine_budget_mib * MIB * 5 > plan.container_limit_bytes * 4
        or any(
            type(host) is not HostResources
            or type(host.max_instances) is not int
            or host.max_instances < 1
            or type(host.native_memory_mib) is not int
            or host.native_memory_mib != host.max_instances * INSTANCE_MEMORY_MIB
            for host in plan.hosts
        )
    ):
        raise ValueError("invalid engine host budget")


class HostSupervisor:
    """One local control process per trusted planned slot.

    Calls are synchronous, bounded control operations; no server event loop or
    user entry point invokes them. Each slot is serialized independently. This
    component only accounts reserved native allowances, not measured process
    RSS or the future actual native engine/worker allocations.
    """

    def __init__(self, plan: HostPoolPlan) -> None:
        _validate_plan(plan)
        self._plan = plan
        self._closed = threading.Event()
        self._slots = {resource.slot: _Slot(resource) for resource in plan.hosts}

    @property
    def charged_native_mib(self) -> int:
        # Diagnostic snapshot: intentionally conservative while a startup,
        # uncertain exit, failed cleanup or native handle remains charged.
        return sum(slot.resources.native_memory_mib for slot in self._slots.values() if slot.record)

    def ensure_control_host(self, tenant_id: UUID) -> HostHandle:
        slot = self._plan.layout.route(tenant_id)
        return self._slots[slot].ensure(self._closed)

    def cancel(
        self,
        handle: HostHandle,
        tenant_id: UUID,
        query_id: UUID,
        tenant_generation: int,
    ) -> AckStatus:
        if type(handle) is not HostHandle or handle.slot != self._plan.layout.route(tenant_id):
            raise EngineRestarted()
        return self._slots[handle.slot].cancel(
            handle, tenant_id, query_id, tenant_generation, self._closed
        )

    def close(self) -> bool:
        self._closed.set()
        results = [slot.shutdown() for slot in self._slots.values()]
        return all(results)
