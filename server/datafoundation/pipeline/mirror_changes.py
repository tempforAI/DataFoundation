"""Bounded public change-page consumer (03 §7.3; 08 §11).

This is a pure parser, not an external request or a mirror registration. The
future worker must obtain current ontology and service-account scope, verify
installation, source/object version and field permissions before/after each
read, commit the real lake snapshot and reconcile before advancing the cursor.
An actual user-facing mirror remains forbidden until inherit_object binding is
proved; this parser confers no authorization to disclose any record.
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

_KEY = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*\Z")
_INSTANT = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.([0-9]{1,9}))?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])\Z"
)
_MAX_ITEMS = 500
_MAX_CURSOR = 4096
_MAX_NODES = 200_000
_MAX_TEXT_BYTES = 2 * 1024 * 1024


class MirrorPageInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("mirror_page_invalid")


def _key(raw: object) -> str:
    if not isinstance(raw, str) or len(raw) > 64 or not _KEY.fullmatch(raw):
        raise MirrorPageInvalid()
    return raw


def _uuid(raw: object) -> UUID:
    try:
        if not isinstance(raw, str) or len(raw) != 36:
            raise MirrorPageInvalid()
        value = UUID(raw)
        if value.int == 0 or str(value) != raw:
            raise MirrorPageInvalid()
        return value
    except ValueError:
        raise MirrorPageInvalid() from None


@dataclass(frozen=True, order=True)
class Instant:
    # Go's public timestamps can carry RFC3339Nano. Do not truncate to Python
    # datetime microseconds before ordering or matching the two change streams.
    nanoseconds: int
    original: str = field(compare=False, repr=False)


def _instant(raw: object) -> Instant:
    if not isinstance(raw, str) or len(raw) > 40 or raw.endswith("-00:00"):
        raise MirrorPageInvalid()
    match = _INSTANT.fullmatch(raw)
    if match is None:
        raise MirrorPageInvalid()
    try:
        value = datetime.fromisoformat(match[1] + match[3])
        if value.utcoffset() is None:
            raise MirrorPageInvalid()
        delta = value - datetime(1970, 1, 1, tzinfo=UTC)
        fraction = int((match[2] or "").ljust(9, "0"))
        return Instant((delta.days * 86400 + delta.seconds) * 10**9 + fraction, raw)
    except (ValueError, OverflowError):
        raise MirrorPageInvalid() from None


def _version(raw: object) -> int:
    if type(raw) is not int or not 1 <= raw < 2**63:
        raise MirrorPageInvalid()
    return raw


def _cursor(raw: object) -> str:
    # Opaque: no base64 decode, timestamp inference, or cursor rewriting.
    if (
        not isinstance(raw, str)
        or not 1 <= len(raw) <= _MAX_CURSOR
        or any(not 0x21 <= ord(char) <= 0x7E for char in raw)
    ):
        raise MirrorPageInvalid()
    return raw


@dataclass
class _Budget:
    nodes: int = 0
    text_bytes: int = 0

    def text(self, raw: str) -> None:
        if "\x00" in raw or len(raw) > _MAX_TEXT_BYTES:
            raise MirrorPageInvalid()
        try:
            self.text_bytes += len(raw.encode("utf-8"))
        except UnicodeError:
            raise MirrorPageInvalid() from None
        if self.text_bytes > _MAX_TEXT_BYTES:
            raise MirrorPageInvalid()

    def visit(self, raw: object, depth: int = 0) -> None:
        self.nodes += 1
        if depth > 16 or self.nodes > _MAX_NODES:
            raise MirrorPageInvalid()
        if raw is None or type(raw) is bool:
            return
        if type(raw) is int:
            # Numeric properties can use DECIMAL(38,...) but not an arbitrarily
            # large Python integer. Type conversion is a later strict step.
            if not -(10**38) < raw < 10**38:
                raise MirrorPageInvalid()
            return
        if type(raw) is float:
            if not math.isfinite(raw):
                raise MirrorPageInvalid()
            return
        if isinstance(raw, str):
            self.text(raw)
            return
        if type(raw) is list:
            if len(raw) > _MAX_NODES - self.nodes:
                raise MirrorPageInvalid()
            for value in raw:
                self.visit(value, depth + 1)
            return
        if type(raw) is dict:
            if len(raw) > _MAX_NODES - self.nodes:
                raise MirrorPageInvalid()
            for key, value in raw.items():
                if not isinstance(key, str):
                    raise MirrorPageInvalid()
                self.text(key)
                self.visit(value, depth + 1)
            return
        raise MirrorPageInvalid()


@dataclass(frozen=True)
class Change:
    op: Literal["upsert", "delete"]
    id: UUID
    time: Instant
    version: int | None
    # Contains only the validated public Record projection. Never log or
    # serialize it from this object into a user-facing error/detail.
    record: Mapping[str, object] | None = field(repr=False)
    missing_properties: frozenset[str] = field(repr=False)


@dataclass(frozen=True)
class ChangesPage:
    items: tuple[Change, ...]
    next_cursor: str = field(repr=False)
    has_more: bool
    watermark: Instant


_RECORD_FIELDS = frozenset(
    {
        "id",
        "object_type",
        "title",
        "data",
        "state",
        "state_label",
        "version",
        "created_by",
        "created_at",
        "updated_by",
        "updated_at",
    }
)


def _upsert(
    raw: dict[str, object], *, object_key: str, expected: frozenset[str], id: UUID, time: Instant
) -> Change:
    record = raw.get("record")
    version = _version(raw.get("version"))
    if (
        type(record) is not dict
        or not _RECORD_FIELDS <= set(record)
        or _uuid(record["id"]) != id
        or record["object_type"] != object_key
        or _version(record["version"]) != version
        or _instant(record["updated_at"]) != time
        or _instant(record["created_at"]) > time
        or any(
            not isinstance(record[k], str) or len(record[k]) > 10_000
            for k in ("title", "state", "state_label")
        )
        or type(record["data"]) is not dict
    ):
        raise MirrorPageInvalid()
    for field_name in ("created_by", "updated_by"):
        if record[field_name] is not None:
            _uuid(record[field_name])
    data = record["data"]
    if len(data) > 1000 or not all(_key(key) in expected for key in data):
        # An ontology/property scope change needs authoritative revalidation.
        # Never silently store a property just because it appeared on the wire.
        raise MirrorPageInvalid()
    projection = {key: copy.deepcopy(record[key]) for key in _RECORD_FIELDS}
    # The protocol can omit unset or inaccessible values; this parser cannot
    # determine which. Preserve omission explicitly, rather than casting it to
    # NULL, retaining an old hidden value, or claiming full-field visibility.
    return Change("upsert", id, time, version, projection, expected - data.keys())


def parse_page(
    raw: object,
    *,
    object_key: str,
    expected_properties: frozenset[str],
    previous_cursor: str | None,
    requested_limit: int,
) -> ChangesPage:
    """Parse one page only; cursor advancement requires external real commit.

    Unknown additive response metadata is ignored, but it still counts toward
    the payload budget. Unknown dynamic record data keys fail closed until
    the current ontology and permitted property set have been refreshed.
    """
    _key(object_key)
    if len(expected_properties) > 1000 or any(_key(k) != k for k in expected_properties):
        raise MirrorPageInvalid()
    if previous_cursor is not None:
        _cursor(previous_cursor)
    if (
        type(requested_limit) is not int
        or not 1 <= requested_limit <= _MAX_ITEMS
        or type(raw) is not dict
        or type(raw.get("items")) is not list
        or type(raw.get("has_more")) is not bool
        or len(raw["items"]) > requested_limit
    ):
        raise MirrorPageInvalid()
    # Explicitly bounded whole-page shape before any projection/deep copy.
    _Budget().visit(raw)
    after, watermark = _cursor(raw.get("next_cursor")), _instant(raw.get("watermark"))
    has_more = raw["has_more"]
    if previous_cursor == after and (has_more or raw["items"]):
        raise MirrorPageInvalid()
    items = []
    latest: Instant | None = None
    stream_last: dict[str, tuple[Instant, UUID]] = {}
    for row in raw["items"]:
        if type(row) is not dict:
            raise MirrorPageInvalid()
        id = _uuid(row.get("id"))
        op = row.get("op")
        if op == "upsert":
            time = _instant(row.get("updated_at"))
            change = _upsert(
                row, object_key=object_key, expected=expected_properties, id=id, time=time
            )
        elif op == "delete":
            time = _instant(row.get("at"))
            change = Change("delete", id, time, None, None, frozenset())
        else:
            raise MirrorPageInvalid()
        previous = stream_last.get(change.op)
        if (
            time > watermark
            or latest is not None
            and time < latest
            or previous is not None
            and (time, id) <= previous
        ):
            raise MirrorPageInvalid()
        # Do not reorder same-time events from the two streams. Their supplied
        # order is the public contract; a record may upsert then delete.
        stream_last[change.op] = time, id
        latest = time
        items.append(change)
    return ChangesPage(tuple(items), after, has_more, watermark)
