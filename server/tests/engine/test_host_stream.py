"""Pure stream transport contract; opaque bytes are not asserted to be Arrow."""

import hashlib
from dataclasses import replace
from uuid import UUID

import pytest

from datafoundation.engine.host_control import ExecuteRef
from datafoundation.engine.host_stream import (
    DIGEST_BYTES,
    MAX_CHUNK,
    MAX_CHUNKS,
    MAX_STREAM_BYTES,
    FrameKind,
    ResultHeader,
    ResultReceiver,
    StreamProtocolError,
    control_size,
    decode_header,
)

REF = ExecuteRef(UUID(int=1), UUID(int=2), UUID(int=3), 4)


def test_fixed_prefix_and_roundtrip() -> None:
    assert control_size(b"\x00\x00\x00\x00") is None
    assert control_size((2048).to_bytes(4, "big")) == 2048
    for raw in (b"", (2049).to_bytes(4, "big")):
        with pytest.raises(StreamProtocolError):
            control_size(raw)
    header = ResultHeader(REF, FrameKind.DATA, 0, 3)
    assert decode_header(header.encode()) == header


def test_stream_completion_requires_order_exact_length_and_digest() -> None:
    receiver = ResultReceiver(REF, byte_limit=6)
    for sequence, chunk in enumerate((b"abc", b"def")):
        wire = ResultHeader(REF, FrameKind.DATA, sequence, len(chunk)).encode()
        assert receiver.payload_size(wire) == len(chunk)
        assert receiver.accept(wire, chunk) == chunk
        assert not receiver.transport_complete
    end = ResultHeader(REF, FrameKind.END, 2, DIGEST_BYTES).encode()
    assert receiver.accept(end, hashlib.sha256(b"abcdef").digest()) is None
    assert receiver.transport_complete
    with pytest.raises(StreamProtocolError):
        receiver.payload_size(end)
    assert not receiver.transport_complete


@pytest.mark.parametrize(
    "reference",
    [
        replace(REF, tenant_id=UUID(int=11)),
        replace(REF, request_id=UUID(int=11)),
        replace(REF, query_id=UUID(int=11)),
        replace(REF, generation=11),
    ],
)
def test_correlation_mismatch_poisoned(reference: ExecuteRef) -> None:
    receiver = ResultReceiver(REF, byte_limit=4)
    wire = ResultHeader(reference, FrameKind.DATA, 0, 1).encode()
    with pytest.raises(StreamProtocolError):
        receiver.payload_size(wire)
    with pytest.raises(StreamProtocolError):
        receiver.accept(ResultHeader(REF, FrameKind.DATA, 0, 1).encode(), b"x")


def test_preflight_budget_and_sequence() -> None:
    for header in (
        ResultHeader(REF, FrameKind.DATA, 1, 1),
        ResultHeader(REF, FrameKind.DATA, 0, 5),
        ResultHeader(REF, FrameKind.END, 0, DIGEST_BYTES),
    ):
        receiver = ResultReceiver(REF, byte_limit=4)
        with pytest.raises(StreamProtocolError):
            receiver.payload_size(header.encode())
    for sequence, length in ((0, MAX_CHUNK + 1), (MAX_CHUNKS, 1), (0, 0)):
        with pytest.raises(StreamProtocolError):
            ResultHeader(REF, FrameKind.DATA, sequence, length)
    with pytest.raises(StreamProtocolError):
        ResultReceiver(REF, byte_limit=MAX_STREAM_BYTES + 1)


def test_bad_digest_or_abort_never_complete() -> None:
    receiver = ResultReceiver(REF, byte_limit=1)
    wire = ResultHeader(REF, FrameKind.DATA, 0, 1).encode()
    receiver.accept(wire, b"x")
    end = ResultHeader(REF, FrameKind.END, 1, DIGEST_BYTES).encode()
    with pytest.raises(StreamProtocolError):
        receiver.accept(end, bytes(DIGEST_BYTES))
    assert not receiver.transport_complete
    receiver = ResultReceiver(REF, byte_limit=1)
    receiver.abort()
    with pytest.raises(StreamProtocolError):
        receiver.accept(wire, b"x")


def test_cumulative_cap_partial_payload_and_duplicate_sequence() -> None:
    first = ResultHeader(REF, FrameKind.DATA, 0, 2).encode()
    second = ResultHeader(REF, FrameKind.DATA, 1, 2).encode()
    receiver = ResultReceiver(REF, byte_limit=3)
    receiver.accept(first, b"ab")
    with pytest.raises(StreamProtocolError):
        receiver.payload_size(second)
    assert receiver.received == 2
    assert not receiver.transport_complete
    receiver = ResultReceiver(REF, byte_limit=5)
    with pytest.raises(StreamProtocolError):
        receiver.accept(first, b"a")
    assert receiver.received == 0
    with pytest.raises(StreamProtocolError):
        receiver.accept(first, b"ab")
    receiver = ResultReceiver(REF, byte_limit=5)
    receiver.accept(first, b"ab")
    with pytest.raises(StreamProtocolError):
        receiver.accept(first, b"ab")
    assert receiver.received == 2


def test_fixed_header_invalid_version_direction_kind_and_extra_length() -> None:
    wire = ResultHeader(REF, FrameKind.DATA, 0, 1).encode()
    invalid = (
        wire[:3],
        wire + b"x",
        b"\x00\x00\x00\x01" + wire[4:],
        wire[:4] + b"\xff" + wire[5:],
        wire[:5] + b"\xff" + wire[6:],
    )
    for raw in invalid:
        receiver = ResultReceiver(REF, byte_limit=1)
        with pytest.raises(StreamProtocolError):
            receiver.payload_size(raw)
        with pytest.raises(StreamProtocolError):
            receiver.payload_size(wire)


def test_exact_max_chunks_then_end() -> None:
    # Only 1 KiB total, no large allocation or native workload.
    receiver = ResultReceiver(REF, byte_limit=MAX_CHUNKS)
    for sequence in range(MAX_CHUNKS):
        wire = ResultHeader(REF, FrameKind.DATA, sequence, 1).encode()
        assert receiver.payload_size(wire) == 1
        receiver.accept(wire, b"x")
    assert not receiver.transport_complete
    end = ResultHeader(REF, FrameKind.END, MAX_CHUNKS, DIGEST_BYTES).encode()
    receiver.accept(end, hashlib.sha256(b"x" * MAX_CHUNKS).digest())
    assert receiver.transport_complete
