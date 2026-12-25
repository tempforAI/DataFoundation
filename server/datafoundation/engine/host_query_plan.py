"""Closed metadata/data envelope for a future trusted parent-created query plan.

No operation dispatch, process, arbitrary object, pickle, SQL execution, path
or credential is implemented here. A decoded plan is not authorization; only
the parent gateway may build one after its real rewrite and admission pass.
"""

from __future__ import annotations

import json
import re
import struct
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from uuid import UUID

from datafoundation.engine.host_control import MAX_GENERATION, ExecuteRef
from datafoundation.engine.host_plan import HostSlot

# Conservative first-component transport ceilings. This is not an increase to
# existing user query limits, nor a measured aggregate resident memory budget.
MAX_PLAN_BYTES = 4 * 1024 * 1024
MAX_SQL_BYTES = 1024 * 1024
MAX_PARAM_BYTES = 1024 * 1024
MAX_PARAMETERS = 4096
MAX_FILES = 32
MAX_VISIBLE = 32
MAX_VISIBLE_KEYS = 20_000
MAX_VISIBLE_TOTAL_KEYS = 20_000
MAX_VISIBLE_BYTES = 2 * 1024 * 1024
MAX_RESULT_BYTES = 32 * 1024 * 1024
MAX_ROWS = 10_000
_HEADER = struct.Struct(">4sI")
PLAN_HEADER_BYTES = _HEADER.size
_MAGIC = b"DFP1"
_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")
_VISIBLE = re.compile(r"__vis_[0-9]{1,3}")


class PlanProtocolError(ValueError):
    def __init__(self) -> None:
        super().__init__("invalid_engine_host_plan")


def _text(value: object, *, limit: int) -> str:
    if type(value) is not str or "\x00" in value:
        raise PlanProtocolError()
    try:
        if len(value.encode("utf-8", errors="strict")) > limit:
            raise PlanProtocolError()
    except UnicodeError:
        raise PlanProtocolError() from None
    return value


def _integer(value: object, *, minimum: int = 0, maximum: int = MAX_GENERATION) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise PlanProtocolError()
    return value


def _uuid(value: object) -> UUID:
    if type(value) is not UUID or value.int == 0:
        raise PlanProtocolError()
    return value


def _parse_uuid(raw: object) -> UUID:
    if type(raw) is not str or len(raw) != 36:
        raise PlanProtocolError()
    try:
        value = UUID(raw)
    except ValueError:
        raise PlanProtocolError() from None
    if str(value) != raw:
        raise PlanProtocolError()
    return _uuid(value)


def _decimal(value: object) -> str:
    if type(value) is not Decimal or not value.is_finite():
        raise PlanProtocolError()
    # Preserve the exact decimal value without scientific-notation expansion.
    parts = value.as_tuple()
    exp = parts.exponent
    if (
        not isinstance(exp, int)
        or not -38 <= exp <= 38
        or len(parts.digits) > 38
        or (exp > 0 and len(parts.digits) + exp > 38)
    ):
        raise PlanProtocolError()
    return str(value)


type Scalar = str | int | Decimal


def _scalar(value: object) -> tuple[str, str | int]:
    if type(value) is str:
        return "text", _text(value, limit=MAX_PARAM_BYTES)
    if type(value) is int:
        _integer(value, minimum=-(2**127), maximum=2**127 - 1)
        return "int", value
    if type(value) is Decimal:
        return "decimal", _decimal(value)
    raise PlanProtocolError()


def _decode_scalar(kind: object, value: object) -> Scalar:
    if kind == "text":
        return _text(value, limit=MAX_PARAM_BYTES)
    if kind == "int":
        return _integer(value, minimum=-(2**127), maximum=2**127 - 1)
    if kind == "decimal":
        raw = _text(value, limit=128)
        try:
            parsed = Decimal(raw)
        except InvalidOperation:
            raise PlanProtocolError() from None
        if _decimal(parsed) != raw:
            raise PlanProtocolError()
        return parsed
    raise PlanProtocolError()


@dataclass(frozen=True)
class FileRef:
    """Rootless immutable registered file identity; no arbitrary path."""

    dataset: UUID
    source: UUID
    version: UUID
    name: str
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int

    def __post_init__(self) -> None:
        for value in (self.dataset, self.source, self.version):
            _uuid(value)
        if type(self.name) is not str or _NAME.fullmatch(self.name) is None:
            raise PlanProtocolError()
        for number in (self.device, self.inode, self.mtime_ns, self.ctime_ns):
            _integer(number, maximum=2**64 - 1)
        _integer(self.size, minimum=1)


@dataclass(frozen=True)
class VisibleRef:
    name: str
    keys: tuple[tuple[str, ...], ...] = field(repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.name) is not str
            or _VISIBLE.fullmatch(self.name) is None
            or type(self.keys) is not tuple
            or not 1 <= len(self.keys) <= MAX_VISIBLE_KEYS
        ):
            raise PlanProtocolError()
        if type(self.keys[0]) is not tuple:
            raise PlanProtocolError()
        width = len(self.keys[0])
        if not 1 <= width <= 3:
            raise PlanProtocolError()
        size = 0
        for row in self.keys:
            if type(row) is not tuple or len(row) != width:
                raise PlanProtocolError()
            for value in row:
                size += len(_text(value, limit=MAX_VISIBLE_BYTES).encode("utf-8"))
                if size > MAX_VISIBLE_BYTES:
                    raise PlanProtocolError()


@dataclass(frozen=True)
class QueryPlan:
    reference: ExecuteRef
    slot: HostSlot
    host_generation: int
    authz_version: int
    policy_version: int
    sql: str = field(repr=False)
    params: tuple[tuple[str, Scalar], ...] = field(repr=False)
    files: tuple[FileRef, ...] = field(repr=False)
    visible: tuple[VisibleRef, ...] = field(repr=False)
    max_rows: int
    timeout_s: int
    max_result_bytes: int

    def __post_init__(self) -> None:
        if type(self.reference) is not ExecuteRef or type(self.slot) is not HostSlot:
            raise PlanProtocolError()
        if (
            self.slot.exclusive_tenant is not None
            and self.slot.exclusive_tenant != self.reference.tenant_id
        ):
            raise PlanProtocolError()
        _integer(self.host_generation, minimum=1)
        _integer(self.authz_version)
        _integer(self.policy_version)
        if not _text(self.sql, limit=MAX_SQL_BYTES):
            raise PlanProtocolError()
        _integer(self.max_rows, minimum=1, maximum=MAX_ROWS)
        _integer(self.timeout_s, minimum=1, maximum=30)
        _integer(self.max_result_bytes, minimum=2, maximum=MAX_RESULT_BYTES)
        if (
            type(self.params) is not tuple
            or len(self.params) > MAX_PARAMETERS
            or type(self.files) is not tuple
            or not 1 <= len(self.files) <= MAX_FILES
            or type(self.visible) is not tuple
            or len(self.visible) > MAX_VISIBLE
        ):
            raise PlanProtocolError()
        size = 0
        for i, pair in enumerate(self.params):
            if type(pair) is not tuple or len(pair) != 2:
                raise PlanProtocolError()
            name, value = pair
            if name != f"df_p_{i}":
                raise PlanProtocolError()
            _, data = _scalar(value)
            size += len(str(data).encode("utf-8"))
            if size > MAX_PARAM_BYTES:
                raise PlanProtocolError()
        if any(type(f) is not FileRef for f in self.files) or len(
            {f.dataset for f in self.files}
        ) != len(self.files):
            raise PlanProtocolError()
        if any(type(v) is not VisibleRef for v in self.visible) or len(
            {v.name for v in self.visible}
        ) != len(self.visible):
            raise PlanProtocolError()
        if sum(len(ref.keys) for ref in self.visible) > MAX_VISIBLE_TOTAL_KEYS:
            raise PlanProtocolError()
        total = sum(
            len(value.encode("utf-8")) for ref in self.visible for row in ref.keys for value in row
        )
        if total > MAX_VISIBLE_BYTES:
            raise PlanProtocolError()


def _file_document(f: FileRef) -> list[object]:
    return [
        str(f.dataset),
        str(f.source),
        str(f.version),
        f.name,
        f.device,
        f.inode,
        f.size,
        f.mtime_ns,
        f.ctime_ns,
    ]


def encode_plan(plan: QueryPlan) -> bytes:
    """Opaque candidate packet; existing supervisor has no plan dispatch."""
    if type(plan) is not QueryPlan:
        raise PlanProtocolError()
    plan.__post_init__()
    r = plan.reference
    body = {
        "request": str(r.request_id),
        "tenant": str(r.tenant_id),
        "query": str(r.query_id),
        "generation": r.generation,
        "host_generation": plan.host_generation,
        "slot": [
            plan.slot.shared_index,
            str(plan.slot.exclusive_tenant) if plan.slot.exclusive_tenant else None,
        ],
        "authz": plan.authz_version,
        "policy": plan.policy_version,
        "sql": plan.sql,
        "params": [[name, *_scalar(value)] for name, value in plan.params],
        "files": [_file_document(f) for f in plan.files],
        "visible": [[v.name, v.keys] for v in plan.visible],
        "rows": plan.max_rows,
        "timeout": plan.timeout_s,
        "result_bytes": plan.max_result_bytes,
    }
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    if not 1 <= len(raw) <= MAX_PLAN_BYTES:
        raise PlanProtocolError()
    return _HEADER.pack(_MAGIC, len(raw)) + raw


def payload_size(header: bytes) -> int:
    if type(header) is not bytes or len(header) != PLAN_HEADER_BYTES:
        raise PlanProtocolError()
    magic, size = _HEADER.unpack(header)
    if magic != _MAGIC:
        raise PlanProtocolError()
    return _integer(size, minimum=1, maximum=MAX_PLAN_BYTES)


def _pairs(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise PlanProtocolError()
        result[key] = value
    return result


def _reject(_: str) -> object:
    raise PlanProtocolError()


def _list(raw: object, *, maximum: int, minimum: int = 0) -> list[object]:
    if type(raw) is not list or not minimum <= len(raw) <= maximum:
        raise PlanProtocolError()
    return raw


def _file(raw: object) -> FileRef:
    a = _list(raw, minimum=9, maximum=9)
    return FileRef(
        _parse_uuid(a[0]),
        _parse_uuid(a[1]),
        _parse_uuid(a[2]),
        _text(a[3], limit=63),
        _integer(a[4], maximum=2**64 - 1),
        _integer(a[5], maximum=2**64 - 1),
        _integer(a[6], minimum=1),
        _integer(a[7], maximum=2**64 - 1),
        _integer(a[8], maximum=2**64 - 1),
    )


def _visible(raw: object) -> VisibleRef:
    a = _list(raw, minimum=2, maximum=2)
    rows = _list(a[1], minimum=1, maximum=MAX_VISIBLE_KEYS)
    return VisibleRef(
        _text(a[0], limit=10),
        tuple(
            tuple(_text(v, limit=MAX_VISIBLE_BYTES) for v in _list(row, minimum=1, maximum=3))
            for row in rows
        ),
    )


def decode_plan(frame: bytes) -> QueryPlan:
    """Decode data only. Must not be connected to a command/execute action."""
    if type(frame) is not bytes or len(frame) < PLAN_HEADER_BYTES:
        raise PlanProtocolError()
    if len(frame) != PLAN_HEADER_BYTES + payload_size(frame[:PLAN_HEADER_BYTES]):
        raise PlanProtocolError()
    try:
        body = json.loads(
            frame[PLAN_HEADER_BYTES:].decode("utf-8", errors="strict"),
            object_pairs_hook=_pairs,
            parse_constant=_reject,
            parse_float=_reject,
        )
        if type(body) is not dict or set(body) != {
            "request",
            "tenant",
            "query",
            "generation",
            "host_generation",
            "slot",
            "authz",
            "policy",
            "sql",
            "params",
            "files",
            "visible",
            "rows",
            "timeout",
            "result_bytes",
        }:
            raise PlanProtocolError()
        slot = _list(body["slot"], minimum=2, maximum=2)
        if slot[0] is None:
            host_slot = HostSlot(exclusive_tenant=_parse_uuid(slot[1]))
        elif slot[1] is None:
            host_slot = HostSlot(shared_index=_integer(slot[0], maximum=7))
        else:
            raise PlanProtocolError()
        params = []
        for row in _list(body["params"], maximum=MAX_PARAMETERS):
            a = _list(row, minimum=3, maximum=3)
            params.append((_text(a[0], limit=24), _decode_scalar(a[1], a[2])))
        return QueryPlan(
            ExecuteRef(
                _parse_uuid(body["request"]),
                _parse_uuid(body["tenant"]),
                _parse_uuid(body["query"]),
                _integer(body["generation"], minimum=1),
            ),
            host_slot,
            _integer(body["host_generation"], minimum=1),
            _integer(body["authz"]),
            _integer(body["policy"]),
            _text(body["sql"], limit=MAX_SQL_BYTES),
            tuple(params),
            tuple(_file(f) for f in _list(body["files"], minimum=1, maximum=MAX_FILES)),
            tuple(_visible(v) for v in _list(body["visible"], maximum=MAX_VISIBLE)),
            _integer(body["rows"], minimum=1, maximum=MAX_ROWS),
            _integer(body["timeout"], minimum=1, maximum=30),
            _integer(body["result_bytes"], minimum=2, maximum=MAX_RESULT_BYTES),
        )
    except (ValueError, TypeError, RecursionError, UnicodeError, InvalidOperation):
        raise PlanProtocolError() from None


def require_expected_context(
    plan: QueryPlan,
    *,
    reference: ExecuteRef,
    slot: HostSlot,
    host_generation: int,
    authz_version: int,
    policy_version: int,
) -> None:
    """Check a locally expected admission binding, not claims from the packet.

    The future child/parent dispatcher must additionally prove current mount
    identity and one-shot admission; this function never authorizes execution.
    """
    if (
        type(plan) is not QueryPlan
        or type(reference) is not ExecuteRef
        or type(slot) is not HostSlot
        or plan.reference != reference
        or plan.slot != slot
        or plan.host_generation != _integer(host_generation, minimum=1)
        or plan.authz_version != _integer(authz_version)
        or plan.policy_version != _integer(policy_version)
    ):
        raise PlanProtocolError()
