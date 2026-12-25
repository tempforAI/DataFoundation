"""Versioned bounded control envelopes for future parent/host IPC.

No SQL, arbitrary command, attachment, filesystem path, parameter or result data
is accepted. ExecuteRef is correlation metadata only, NOT authority to execute.
The future trusted plan/Arrow channel and host supervision are not implemented.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

PROTOCOL_VERSION = 1
MAX_CONTROL_BYTES = 2048
HEADER_BYTES = 4
MAX_GENERATION = 2**63 - 1
MAX_ACTIVE_QUERIES = 200 * 16  # Existing configuration absolute maxima.


class ControlProtocolError(ValueError):
    def __init__(self) -> None:
        super().__init__("invalid_engine_host_control")


def _uuid(value: object) -> UUID:
    if type(value) is not UUID or value.int == 0:
        raise ControlProtocolError()
    return value


def _generation(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_GENERATION:
        raise ControlProtocolError()
    return value


@dataclass(frozen=True)
class ExecuteRef:
    request_id: UUID
    tenant_id: UUID
    query_id: UUID
    generation: int

    def __post_init__(self) -> None:
        _uuid(self.request_id)
        _uuid(self.tenant_id)
        _uuid(self.query_id)
        _generation(self.generation)


@dataclass(frozen=True)
class CancelQuery:
    request_id: UUID
    tenant_id: UUID
    query_id: UUID
    generation: int

    def __post_init__(self) -> None:
        _uuid(self.request_id)
        _uuid(self.tenant_id)
        _uuid(self.query_id)
        _generation(self.generation)


@dataclass(frozen=True)
class CloseTenant:
    request_id: UUID
    tenant_id: UUID
    generation: int

    def __post_init__(self) -> None:
        _uuid(self.request_id)
        _uuid(self.tenant_id)
        _generation(self.generation)


@dataclass(frozen=True)
class HealthCheck:
    request_id: UUID

    def __post_init__(self) -> None:
        _uuid(self.request_id)


class Operation(StrEnum):
    EXECUTE = "execute_ref"
    CANCEL = "cancel"
    CLOSE = "close_tenant"


class AckStatus(StrEnum):
    ACCEPTED = "accepted"
    STALE = "stale_generation"
    NOT_FOUND = "not_found"
    BUSY = "busy"
    REJECTED = "rejected"


class HostState(StrEnum):
    READY = "ready"
    DRAINING = "draining"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class ControlAck:
    request_id: UUID
    operation: Operation
    status: AckStatus

    def __post_init__(self) -> None:
        _uuid(self.request_id)
        if type(self.operation) is not Operation or type(self.status) is not AckStatus:
            raise ControlProtocolError()


@dataclass(frozen=True)
class HealthReply:
    request_id: UUID
    host_generation: int
    state: HostState
    active_queries: int

    def __post_init__(self) -> None:
        _uuid(self.request_id)
        _generation(self.host_generation)
        if (
            type(self.state) is not HostState
            or type(self.active_queries) is not int
            or not 0 <= self.active_queries <= MAX_ACTIVE_QUERIES
        ):
            raise ControlProtocolError()


type ParentControl = ExecuteRef | CancelQuery | CloseTenant | HealthCheck
type HostControl = ControlAck | HealthReply


def frame_payload_size(header: bytes) -> int:
    """Check a fixed header before any future pipe implementation reads payload."""
    if type(header) is not bytes or len(header) != HEADER_BYTES:
        raise ControlProtocolError()
    length = int.from_bytes(header, "big")
    if not 1 <= length <= MAX_CONTROL_BYTES:
        raise ControlProtocolError()
    return length


def _frame(body: dict[str, object]) -> bytes:
    raw = json.dumps(body, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")
    if not 1 <= len(raw) <= MAX_CONTROL_BYTES:
        raise ControlProtocolError()
    return struct.pack(">I", len(raw)) + raw


def encode_parent(message: ParentControl) -> bytes:
    if type(message) not in (ExecuteRef, CancelQuery, CloseTenant, HealthCheck):
        raise ControlProtocolError()
    message.__post_init__()
    common: dict[str, object] = {
        "v": PROTOCOL_VERSION,
        "request_id": str(message.request_id),
    }
    if type(message) is ExecuteRef or type(message) is CancelQuery:
        common.update(
            kind="execute_ref" if type(message) is ExecuteRef else "cancel",
            tenant_id=str(message.tenant_id),
            query_id=str(message.query_id),
            generation=message.generation,
        )
    elif type(message) is CloseTenant:
        common.update(
            kind="close_tenant",
            tenant_id=str(message.tenant_id),
            generation=message.generation,
        )
    elif type(message) is HealthCheck:
        common.update(kind="health")
    else:
        raise ControlProtocolError()
    return _frame(common)


def encode_host(message: HostControl) -> bytes:
    if type(message) not in (ControlAck, HealthReply):
        raise ControlProtocolError()
    message.__post_init__()
    common: dict[str, object] = {
        "v": PROTOCOL_VERSION,
        "request_id": str(message.request_id),
    }
    if type(message) is ControlAck:
        common.update(kind="ack", operation=message.operation.value, status=message.status.value)
    elif type(message) is HealthReply:
        common.update(
            kind="health_reply",
            host_generation=message.host_generation,
            state=message.state.value,
            active_queries=message.active_queries,
        )
    else:
        raise ControlProtocolError()
    return _frame(common)


def _pairs(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise ControlProtocolError()
        result[key] = value
    return result


def _reject_constant(_: str) -> object:
    raise ControlProtocolError()


def _decode(frame: bytes) -> dict[str, object]:
    if type(frame) is not bytes or len(frame) < HEADER_BYTES:
        raise ControlProtocolError()
    length = frame_payload_size(frame[:HEADER_BYTES])
    if len(frame) != length + HEADER_BYTES:
        raise ControlProtocolError()
    try:
        raw = json.loads(
            frame[HEADER_BYTES:].decode("utf-8", errors="strict"),
            object_pairs_hook=_pairs,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        raise ControlProtocolError() from None
    if type(raw) is not dict or type(raw.get("v")) is not int or raw.get("v") != PROTOCOL_VERSION:
        raise ControlProtocolError()
    return raw


def _keys(body: dict[str, object], *names: str) -> None:
    if set(body) != {"v", "kind", "request_id", *names}:
        raise ControlProtocolError()


def _read_uuid(value: object) -> UUID:
    if type(value) is not str or len(value) != 36:
        raise ControlProtocolError()
    try:
        result = UUID(value)
    except ValueError:
        raise ControlProtocolError() from None
    if str(result) != value:
        raise ControlProtocolError()
    return _uuid(result)


def decode_parent(frame: bytes) -> ParentControl:
    body = _decode(frame)
    request = _read_uuid(body.get("request_id"))
    kind = body.get("kind")
    if kind in ("execute_ref", "cancel"):
        _keys(body, "tenant_id", "query_id", "generation")
        tenant = _read_uuid(body["tenant_id"])
        query = _read_uuid(body["query_id"])
        generation = _generation(body["generation"])
        if kind == "execute_ref":
            return ExecuteRef(request, tenant, query, generation)
        return CancelQuery(request, tenant, query, generation)
    if kind == "close_tenant":
        _keys(body, "tenant_id", "generation")
        return CloseTenant(request, _read_uuid(body["tenant_id"]), _generation(body["generation"]))
    if kind == "health":
        _keys(body)
        return HealthCheck(request)
    raise ControlProtocolError()


def _text(value: object) -> str:
    if type(value) is not str:
        raise ControlProtocolError()
    return value


def decode_host(frame: bytes) -> HostControl:
    body = _decode(frame)
    request = _read_uuid(body.get("request_id"))
    kind = body.get("kind")
    try:
        if kind == "ack":
            _keys(body, "operation", "status")
            return ControlAck(
                request,
                Operation(_text(body["operation"])),
                AckStatus(_text(body["status"])),
            )
        if kind == "health_reply":
            _keys(body, "host_generation", "active_queries", "state")
            count = body["active_queries"]
            if type(count) is not int:
                raise ControlProtocolError()
            return HealthReply(
                request,
                _generation(body["host_generation"]),
                HostState(_text(body["state"])),
                count,
            )
    except (ValueError, TypeError):
        raise ControlProtocolError() from None
    raise ControlProtocolError()
