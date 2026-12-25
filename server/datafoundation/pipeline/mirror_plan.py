"""Pure, bounded mirror row and commit-intent candidate (08 §11.2, 11.4–11.6).

No table creation, SQL, DML, publication, cursor update or reuse of prior hidden
values. An independently authorized full projection and an exact old-target
state observation are required; dataclasses here are not authorization proof.
The current read adapter does not yet hand the full ontology document and
independent complete-projection proof to this planner. No production caller.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal
from uuid import UUID

from datafoundation.bridge.mirror_source import MirrorRead
from datafoundation.pipeline.mirror_changes import (
    Change,
    Instant,
    MirrorPageInvalid,
    _cursor,
    _instant,
    _key,
    _uuid,
    _version,
)

MAX_PROPERTIES = 500
MAX_ITEMS = 500
MAX_TEXT = 2 * 1024 * 1024
MAX_CELL = 64 * 1024

# First proven shape subset only. Rich text cleansing, choices/labels, dates,
# formula, nested values, attachments and fractional JSON decimals are not
# silently coerced here. A later explicit mapper must cover those contracts.
_TEXT_TYPES = frozenset({"text", "name", "textarea", "phone", "email", "identity", "bank"})
_RESERVED = frozenset(
    {
        "id",
        "title",
        "state",
        "state_label",
        "version",
        "created_by",
        "created_at",
        "updated_by",
        "updated_at",
        "object_type",
        "_df_loaded_at",
        "_df_run_id",
    }
)
type Sensitivity = Literal["public", "internal", "masked", "secret"]
type Scalar = str | int | Decimal | None


class MirrorPlanInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("mirror_plan_invalid")


def _id(value: object) -> UUID:
    if not isinstance(value, UUID) or value.int == 0:
        raise MirrorPlanInvalid()
    return UUID(str(value))


def _text(value: object, *, maximum: int = MAX_CELL) -> str:
    if type(value) is not str or "\x00" in value:
        raise MirrorPlanInvalid()
    try:
        if len(value.encode("utf-8")) > maximum:
            raise MirrorPlanInvalid()
    except UnicodeError:
        raise MirrorPlanInvalid() from None
    return value


def _sensitivity(value: object) -> Sensitivity:
    # Public Go compact export can omit the derived default. Never infer that
    # absence means public; default this unproved classification to secret.
    if value is None:
        return "secret"
    if value in ("public", "internal", "masked", "secret"):
        if value == "public":
            return "public"
        if value == "internal":
            return "internal"
        if value == "masked":
            return "masked"
        return "secret"
    raise MirrorPlanInvalid()


@dataclass(frozen=True)
class ApprovedProjection:
    """Future independently proved complete authorized property set.

    Must come from authoritative current complete-projection evidence, NOT
    the same possibly trimmed response, a caller's flag, or row presence.
    There is no product constructor/admission path for it yet.
    """

    tenant: UUID
    mirror: UUID
    object_key: str
    ontology_seq: int
    doc_digest: bytes = field(repr=False)
    properties: frozenset[str] = field(repr=False)

    def __post_init__(self) -> None:
        _id(self.tenant)
        _id(self.mirror)
        try:
            _key(self.object_key)
        except MirrorPageInvalid:
            raise MirrorPlanInvalid() from None
        if (
            self.object_key.startswith("sys_")
            or type(self.ontology_seq) is not int
            or not 1 <= self.ontology_seq < 2**63
            or type(self.doc_digest) is not bytes
            or len(self.doc_digest) != 32
            or type(self.properties) is not frozenset
            or not 1 <= len(self.properties) <= MAX_PROPERTIES
        ):
            raise MirrorPlanInvalid()
        try:
            if any(_key(key) in _RESERVED for key in self.properties):
                raise MirrorPlanInvalid()
        except MirrorPageInvalid:
            raise MirrorPlanInvalid() from None


@dataclass(frozen=True)
class MirrorColumn:
    key: str
    engine_type: Literal["VARCHAR", "INTEGER", "DECIMAL(38,0)"]
    sensitivity: Sensitivity
    required: bool

    def __post_init__(self) -> None:
        try:
            if _key(self.key) in _RESERVED:
                raise MirrorPlanInvalid()
        except MirrorPageInvalid:
            raise MirrorPlanInvalid() from None
        if (
            self.engine_type not in {"VARCHAR", "INTEGER", "DECIMAL(38,0)"}
            or self.sensitivity not in {"public", "internal", "masked", "secret"}
            or type(self.required) is not bool
        ):
            raise MirrorPlanInvalid()


@dataclass(frozen=True)
class MirrorShape:
    approved: ApprovedProjection
    columns: tuple[MirrorColumn, ...] = field(repr=False)
    namespace: Literal["zens"] = "zens"

    def __post_init__(self) -> None:
        if (
            type(self.approved) is not ApprovedProjection
            or self.namespace != "zens"
            or type(self.columns) is not tuple
            or any(type(col) is not MirrorColumn for col in self.columns)
            or len(self.columns) != len(self.approved.properties)
            or frozenset(col.key for col in self.columns) != self.approved.properties
        ):
            raise MirrorPlanInvalid()

    @property
    def table(self) -> str:
        return self.approved.object_key


def build_shape(doc: object, approved: ApprovedProjection) -> MirrorShape:
    """Match exact observed public doc bytes and independent property authority.

    Approval for an unpublished seq=0 or a changed/missing property is not
    synthesized. Future DDL/full reconciliation remains out of this atom.
    """
    if type(approved) is not ApprovedProjection:
        raise MirrorPlanInvalid()
    approved.__post_init__()
    if (
        type(doc) is not dict
        or type(doc.get("format")) is not int
        or doc["format"] != 1
        or type(doc.get("object_types")) is not list
    ):
        raise MirrorPlanInvalid()
    try:
        canonical = json.dumps(
            doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        if (
            len(canonical) > 1024 * 1024
            or hashlib.sha256(canonical).digest() != approved.doc_digest
        ):
            raise MirrorPlanInvalid()
        found = [
            x
            for x in doc["object_types"]
            if type(x) is dict and x.get("key") == approved.object_key
        ]
        if len(found) != 1:
            raise MirrorPlanInvalid()
        obj = found[0]
        fields = obj.get("properties")
        if (
            obj.get("status") != "active"
            or obj.get("visibility") not in {"normal", "prominent"}
            or type(fields) is not list
            or len(fields) > MAX_PROPERTIES
        ):
            raise MirrorPlanInvalid()
        columns = []
        for prop in fields:
            if type(prop) is not dict:
                raise MirrorPlanInvalid()
            key = _key(prop.get("key"))
            typ = prop.get("type")
            required = prop.get("required", False)
            if type(required) is not bool:
                raise MirrorPlanInvalid()
            engine_type: Literal["VARCHAR", "INTEGER", "DECIMAL(38,0)"]
            if typ in _TEXT_TYPES:
                engine_type = "VARCHAR"
            elif typ == "age":
                engine_type = "INTEGER"
            elif typ == "number" and type(prop.get("decimals")) is int and prop["decimals"] == 0:
                engine_type = "DECIMAL(38,0)"
            else:
                raise MirrorPlanInvalid()
            columns.append(
                MirrorColumn(key, engine_type, _sensitivity(prop.get("sensitivity")), required)
            )
        return MirrorShape(approved, tuple(sorted(columns, key=lambda col: col.key)))
    except (MirrorPageInvalid, ValueError, TypeError, UnicodeError, RecursionError):
        raise MirrorPlanInvalid() from None


@dataclass(frozen=True)
class KnownRecord:
    """A future exact persisted source-version/time witness, not an estimate."""

    version: int
    updated_at: Instant

    def __post_init__(self) -> None:
        try:
            _version(self.version)
            if (
                type(self.updated_at) is not Instant
                or _instant(self.updated_at.original) != self.updated_at
            ):
                raise MirrorPlanInvalid()
        except MirrorPageInvalid:
            raise MirrorPlanInvalid() from None


@dataclass(frozen=True, repr=False)
class MirrorRow:
    id: UUID
    title: str = field(repr=False)
    state: str
    state_label: str
    version: int
    created_by: UUID | None
    created_at: Instant
    updated_by: UUID | None
    updated_at: Instant
    values: tuple[tuple[str, Scalar], ...] = field(repr=False)


@dataclass(frozen=True)
class UpsertIntent:
    row: MirrorRow = field(repr=False)
    old: KnownRecord | None


@dataclass(frozen=True, repr=False)
class DeleteIntent:
    id: UUID
    at: Instant
    old: KnownRecord | None


type EventIntent = UpsertIntent | DeleteIntent


@dataclass(frozen=True)
class PageIntent:
    """Immutable prospective commit. Not proof of commit or cursor advancement."""

    shape: MirrorShape
    org_authz_version: int
    cursor_before: str | None = field(repr=False)
    cursor_after_candidate: str = field(repr=False)
    watermark: Instant
    has_more: bool
    events: tuple[EventIntent, ...] = field(repr=False)


def _value(value: object, col: MirrorColumn) -> Scalar:
    # An explicitly provided JSON null is retained only for a nonrequired
    # property; omission is rejected earlier and cannot become NULL.
    if value is None:
        if col.required:
            raise MirrorPlanInvalid()
        return None
    if col.engine_type == "VARCHAR":
        return _text(value)
    if col.engine_type == "INTEGER":
        if type(value) is not int or not 0 <= value <= 2**31 - 1:
            raise MirrorPlanInvalid()
        return value
    if col.engine_type == "DECIMAL(38,0)":
        if type(value) is not int or not -(10**38) < value < 10**38:
            raise MirrorPlanInvalid()
        return Decimal(value)
    raise MirrorPlanInvalid()


def _optional_id(value: object) -> UUID | None:
    return None if value is None else _uuid(value)


def _row(event: Change, shape: MirrorShape) -> MirrorRow:
    record = event.record
    if (
        event.op != "upsert"
        or record is None
        or event.missing_properties
        or event.version is None
        or record.get("object_type") != shape.table
        or _uuid(record.get("id")) != event.id
        or _version(record.get("version")) != event.version
        or _instant(record.get("updated_at")) != event.time
        or type(record.get("data")) is not dict
    ):
        raise MirrorPlanInvalid()
    data = record["data"]
    if type(data) is not dict or frozenset(data) != shape.approved.properties:
        raise MirrorPlanInvalid()
    created_at = _instant(record.get("created_at"))
    if created_at > event.time:
        raise MirrorPlanInvalid()
    return MirrorRow(
        event.id,
        _text(record.get("title")),
        _text(record.get("state")),
        _text(record.get("state_label")),
        event.version,
        _optional_id(record.get("created_by")),
        created_at,
        _optional_id(record.get("updated_by")),
        event.time,
        tuple((col.key, _value(data[col.key], col)) for col in shape.columns),
    )


def plan_page(
    read: MirrorRead,
    shape: MirrorShape,
    known: Mapping[UUID, KnownRecord | None],
) -> PageIntent:
    """Build all events or reject the entire page.

    The mapping must explicitly cover each page ID with a future verified
    target snapshot observation; None means explicitly observed absent, not
    missing from a lookup. The writer must verify it again in its durable
    transaction. A replay with ambiguous/equal prior version/time is not
    automatically claimed idempotent; a real commit witness must resolve it.
    """
    try:
        if type(read) is not MirrorRead or type(shape) is not MirrorShape:
            raise MirrorPlanInvalid()
        shape.__post_init__()
        approved = shape.approved
        if (
            read.tenant != approved.tenant
            or read.mirror != approved.mirror
            or read.object_key != approved.object_key
            or read.ontology_seq != approved.ontology_seq
            or read.projection_digest != approved.doc_digest
            or type(read.org_authz_version) is not int
            or not 0 <= read.org_authz_version < 2**63
        ):
            raise MirrorPlanInvalid()
        page = read.page
        before = None if read.previous_cursor is None else _cursor(read.previous_cursor)
        after = _cursor(page.next_cursor)
        watermark = _instant(page.watermark.original)
        if (
            watermark != page.watermark
            or type(page.has_more) is not bool
            or type(page.items) is not tuple
            or len(page.items) > MAX_ITEMS
            or (before == after and (page.items or page.has_more))
        ):
            raise MirrorPlanInvalid()
        ids = {_id(event.id) for event in page.items}
        if len(known) > MAX_ITEMS or set(known) != ids:
            raise MirrorPlanInvalid()
        current = dict(known)
        for state in current.values():
            if state is not None:
                if type(state) is not KnownRecord:
                    raise MirrorPlanInvalid()
                state.__post_init__()
        events: list[EventIntent] = []
        last: Instant | None = None
        deleted: set[UUID] = set()
        total_text = 0
        for event in page.items:
            if (
                type(event) is not Change
                or _instant(event.time.original) != event.time
                or event.time > watermark
                or last is not None
                and event.time < last
                or event.id in deleted
            ):
                raise MirrorPlanInvalid()
            old = current[event.id]
            if old is not None and event.time <= old.updated_at:
                raise MirrorPlanInvalid()
            if event.op == "upsert":
                row = _row(event, shape)
                if old is not None and row.version <= old.version:
                    raise MirrorPlanInvalid()
                total_text += sum(
                    len(v.encode("utf-8")) for v in (row.title, row.state, row.state_label)
                )
                total_text += sum(
                    len(v.encode("utf-8")) for _, v in row.values if isinstance(v, str)
                )
                if total_text > MAX_TEXT:
                    raise MirrorPlanInvalid()
                events.append(UpsertIntent(row, old))
                current[event.id] = KnownRecord(row.version, row.updated_at)
            elif event.op == "delete":
                if (
                    event.version is not None
                    or event.record is not None
                    or event.missing_properties
                ):
                    raise MirrorPlanInvalid()
                events.append(DeleteIntent(event.id, event.time, old))
                current[event.id] = None
                deleted.add(event.id)
            else:
                raise MirrorPlanInvalid()
            last = event.time
        return PageIntent(
            shape, read.org_authz_version, before, after, watermark, page.has_more, tuple(events)
        )
    except (MirrorPageInvalid, ValueError, TypeError, KeyError, AttributeError):
        raise MirrorPlanInvalid() from None
