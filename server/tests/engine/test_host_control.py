"""Pure framing and strict typed metadata tests; no runtime or query execution."""

import json
import struct
from typing import cast
from uuid import UUID

import pytest

from datafoundation.engine.host_control import (
    HEADER_BYTES,
    MAX_CONTROL_BYTES,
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

R = UUID(int=1)
T = UUID(int=2)
Q = UUID(int=3)


def frame(data: dict[str, object]) -> bytes:
    raw = json.dumps(data).encode()
    return struct.pack(">I", len(raw)) + raw


@pytest.mark.parametrize(
    "message",
    [ExecuteRef(R, T, Q, 1), CancelQuery(R, T, Q, 2), CloseTenant(R, T, 3), HealthCheck(R)],
)
def test_parent_control_roundtrip(message: ParentControl) -> None:
    encoded = encode_parent(message)
    assert frame_payload_size(encoded[:HEADER_BYTES]) == len(encoded) - HEADER_BYTES
    assert decode_parent(encoded) == message
    with pytest.raises(ControlProtocolError):
        decode_host(encoded)


@pytest.mark.parametrize(
    "message",
    [ControlAck(R, Operation.CANCEL, AckStatus.ACCEPTED), HealthReply(R, 1, HostState.READY, 2)],
)
def test_host_control_roundtrip(message: HostControl) -> None:
    encoded = encode_host(message)
    assert decode_host(encoded) == message
    with pytest.raises(ControlProtocolError):
        decode_parent(encoded)


def test_control_frame_bounds_and_strict_keys() -> None:
    valid = encode_parent(HealthCheck(R))
    for malformed in (
        b"",
        valid[:3],
        valid[:-1],
        valid + b"x",
        struct.pack(">I", 0),
        struct.pack(">I", MAX_CONTROL_BYTES + 1),
        struct.pack(">I", 1) + b"\xff",
    ):
        with pytest.raises(ControlProtocolError):
            decode_parent(malformed)
    base: dict[str, object] = {
        "v": 1,
        "kind": "execute_ref",
        "request_id": str(R),
        "tenant_id": str(T),
        "query_id": str(Q),
        "generation": 1,
    }
    for extra in ("sql", "command", "parameters", "path", "unrecognized"):
        with pytest.raises(ControlProtocolError):
            decode_parent(frame(base | {extra: "not accepted"}))
    for changes in (
        {"v": True},
        {"v": 2},
        {"generation": True},
        {"generation": 0},
        {"generation": 2**63},
        {"tenant_id": str(UUID(int=0))},
        {"tenant_id": T.hex},
        {"kind": "unknown"},
    ):
        with pytest.raises(ControlProtocolError):
            decode_parent(frame(base | changes))
    raw = f'{{"v":1,"v":1,"kind":"health","request_id":"{R}"}}'.encode()
    with pytest.raises(ControlProtocolError):
        decode_parent(struct.pack(">I", len(raw)) + raw)


def test_invalid_typed_values_fail_closed() -> None:
    with pytest.raises(ControlProtocolError):
        ExecuteRef(R, T, Q, True)
    with pytest.raises(ControlProtocolError):
        ControlAck(R, cast(Operation, "cancel"), AckStatus.ACCEPTED)
    with pytest.raises(ControlProtocolError):
        HealthReply(R, 1, HostState.READY, 3201)
    with pytest.raises(ControlProtocolError):
        encode_parent(cast(ParentControl, object()))
    with pytest.raises(ControlProtocolError):
        encode_host(cast(HostControl, object()))
    health = {
        "v": 1,
        "kind": "health_reply",
        "request_id": str(R),
        "host_generation": 1,
        "state": "ready",
        "active_queries": 0,
    }
    for change in ({"state": "arbitrary"}, {"active_queries": True}, {"active_queries": 3201}):
        with pytest.raises(ControlProtocolError):
            decode_host(frame(health | change))
