"""Bounded transport envelope for a future Arrow IPC decoder.

The existing control prefix is a positive 1..2048 length. Zero reserves a
fixed-width result header on the same trusted parent/host byte channel.
Only correlation, lengths and stream sequencing are checked here. Bytes are
opaque: transport completion is not Arrow validity or permission to publish.
No parser, SQL, process, attachment, path, deserialization or IO is wired.
"""

from __future__ import annotations

import hashlib
import hmac
import struct
from dataclasses import dataclass
from enum import IntEnum
from uuid import UUID

from datafoundation.engine.host_control import (
    MAX_CONTROL_BYTES,
    PROTOCOL_VERSION,
    ExecuteRef,
)

# Conservative transport caps; not an increase to the existing gateway limit.
MAX_CHUNK = 64 * 1024
MAX_STREAM_BYTES = 32 * 1024 * 1024
MAX_CHUNKS = 1024
PREFIX_BYTES = 4
_STREAM = struct.Struct(">IBBIIQ16s16s16s")
STREAM_HEADER_BYTES = _STREAM.size
DIGEST_BYTES = 32


class StreamProtocolError(ValueError):
    def __init__(self) -> None:
        super().__init__("invalid_engine_host_stream")


class FrameKind(IntEnum):
    DATA = 1
    END = 2


def control_size(prefix: bytes) -> int | None:
    """Positive control size, or None for the fixed result-stream header."""
    if type(prefix) is not bytes or len(prefix) != PREFIX_BYTES:
        raise StreamProtocolError()
    size = int.from_bytes(prefix, "big")
    if not 0 <= size <= MAX_CONTROL_BYTES:
        raise StreamProtocolError()
    return size or None


@dataclass(frozen=True)
class ResultHeader:
    reference: ExecuteRef
    kind: FrameKind
    sequence: int
    length: int

    def __post_init__(self) -> None:
        if (
            type(self.reference) is not ExecuteRef
            or type(self.kind) is not FrameKind
            or type(self.sequence) is not int
            or not 0 <= self.sequence <= MAX_CHUNKS
            or type(self.length) is not int
            or (
                self.kind is FrameKind.DATA
                and (not 1 <= self.length <= MAX_CHUNK or self.sequence == MAX_CHUNKS)
            )
            or (self.kind is FrameKind.END and self.length != DIGEST_BYTES)
        ):
            raise StreamProtocolError()

    def encode(self) -> bytes:
        self.__post_init__()
        r = self.reference
        return _STREAM.pack(
            0,
            PROTOCOL_VERSION,
            int(self.kind),
            self.sequence,
            self.length,
            r.generation,
            r.request_id.bytes,
            r.tenant_id.bytes,
            r.query_id.bytes,
        )


def decode_header(raw: bytes) -> ResultHeader:
    if type(raw) is not bytes or len(raw) != STREAM_HEADER_BYTES:
        raise StreamProtocolError()
    prefix, v, kind, seq, length, generation, request, tenant, query = _STREAM.unpack(raw)
    if prefix != 0 or v != PROTOCOL_VERSION:
        raise StreamProtocolError()
    try:
        reference = ExecuteRef(
            UUID(bytes=request), UUID(bytes=tenant), UUID(bytes=query), generation
        )
        return ResultHeader(reference, FrameKind(kind), seq, length)
    except (ValueError, TypeError):
        raise StreamProtocolError() from None


class ResultReceiver:
    """One already-authorized ExecuteRef, no buffering or cross-query routing.

    The caller checks the fixed header *before* reading the exact payload;
    any failure permanently poisons this receiver. The caller must discard
    partial output on protocol loss, timeout, cancellation or revoked policy.
    Final publication additionally requires a locked Arrow decoder and the
    actual gateway schema/row/cell/byte budgets and policy recheck.
    """

    def __init__(self, reference: ExecuteRef, *, byte_limit: int) -> None:
        if (
            type(reference) is not ExecuteRef
            or type(byte_limit) is not int
            or not 1 <= byte_limit <= MAX_STREAM_BYTES
        ):
            raise StreamProtocolError()
        self.reference = reference
        self.byte_limit = byte_limit
        self.sequence = 0
        self.received = 0
        self._digest = hashlib.sha256()
        self.finished = False
        self.failed = False

    def _header(self, raw: bytes) -> ResultHeader:
        if self.finished or self.failed:
            raise StreamProtocolError()
        header = decode_header(raw)
        if (
            header.reference != self.reference
            or header.sequence != self.sequence
            or (header.kind is FrameKind.DATA and self.received + header.length > self.byte_limit)
            or (header.kind is FrameKind.END and self.received == 0)
        ):
            raise StreamProtocolError()
        return header

    def payload_size(self, raw: bytes) -> int:
        """Preflight before allocating or reading any variable-length payload."""
        try:
            return self._header(raw).length
        except StreamProtocolError:
            self.failed = True
            raise

    def accept(self, raw: bytes, payload: bytes) -> bytes | None:
        """Returns an opaque chunk, or None on verified transport END."""
        try:
            header = self._header(raw)
            if type(payload) is not bytes or len(payload) != header.length:
                raise StreamProtocolError()
            if header.kind is FrameKind.END:
                if not hmac.compare_digest(payload, self._digest.digest()):
                    raise StreamProtocolError()
                self.finished = True
                return None
            self._digest.update(payload)
            self.received += len(payload)
            self.sequence += 1
            return payload
        except StreamProtocolError:
            self.failed = True
            raise

    def abort(self) -> None:
        self.failed = True

    @property
    def transport_complete(self) -> bool:
        return self.finished and not self.failed
