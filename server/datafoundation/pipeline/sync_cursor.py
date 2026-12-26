"""Typed cursor and bounded chunk invariants (08 §6.1–6.6).

This component does not read a source, authorize a query, operate a lake or
write a checkpoint.  A later worker must prove source ordering, immutability,
complete reads and successful lake commit before persisting these values.
Unsupported source types and ambiguous chunk boundaries fail before writes.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal

CursorKind = Literal["integer", "date", "timestamp", "timestamptz"]
CursorMode = Literal["incremental", "merge"]
CursorValue = int | date | datetime

_INTEGER = re.compile(r"(?:0|-?[1-9][0-9]{0,18})\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_DATETIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?\Z"
)
_INTERVAL = re.compile(r"(0|[1-9][0-9]{0,8}) (seconds?|minutes?|hours?|days?)\Z")
_MIN_INTEGER = -(2**63)
_MAX_INTEGER = 2**63 - 1


class CursorInvalid(ValueError):
    """Fixed run-error classification; never echo a source value."""

    def __init__(self) -> None:
        super().__init__("sync_cursor_invalid")


@dataclass(frozen=True)
class Cursor:
    kind: CursorKind
    value: CursorValue = field(repr=False)

    def encoded(self) -> str:
        if type(self.value) is int:
            return str(self.value)
        if isinstance(self.value, date):
            return self.value.isoformat()
        raise CursorInvalid()


def parse_cursor(kind: CursorKind, raw: object) -> Cursor:
    """Accept only the typed, lossless subset, preserving source wall time."""
    if kind == "integer":
        if type(raw) is int:
            n = raw
        elif isinstance(raw, str) and _INTEGER.fullmatch(raw):
            n = int(raw)
        else:
            raise CursorInvalid()
        if not _MIN_INTEGER <= n <= _MAX_INTEGER:
            raise CursorInvalid()
        return Cursor(kind, n)
    if not isinstance(raw, str) or len(raw) > 40:
        raise CursorInvalid()
    try:
        if kind == "date" and _DATE.fullmatch(raw):
            return Cursor(kind, date.fromisoformat(raw))
        if kind in ("timestamp", "timestamptz") and _DATETIME.fullmatch(raw):
            value = datetime.fromisoformat(raw)
            # Timestamp WITHOUT time zone is source wall-clock time.  Never
            # convert it through UTC or interpret it using the server timezone.
            if raw.endswith("-00:00") or (
                (value.utcoffset() is not None) != (kind == "timestamptz")
            ):
                raise CursorInvalid()
            return Cursor(kind, value)
    except (ValueError, OverflowError):
        raise CursorInvalid() from None
    raise CursorInvalid()


def _checked(cursor: Cursor) -> Cursor:
    # Re-validate even privately constructed values; dataclass typing is not
    # a runtime trust boundary.  e.g. bool is a subclass of int.
    if type(cursor.value) is int and cursor.kind != "integer":
        raise CursorInvalid()
    return parse_cursor(cursor.kind, cursor.encoded())


def compare(left: Cursor, right: Cursor) -> int:
    """Native typed comparison, never lexicographic comparison of numbers."""
    a, b = _checked(left), _checked(right)
    if a.kind != b.kind:
        raise CursorInvalid()
    x, y = a.value, b.value
    if type(x) is int and type(y) is int:
        return (x > y) - (x < y)
    if isinstance(x, datetime) and isinstance(y, datetime):
        return (x > y) - (x < y)
    if isinstance(x, date) and isinstance(y, date):
        return (x > y) - (x < y)
    raise CursorInvalid()


def _subtract(cursor: Cursor, lookback: object) -> Cursor:
    value = _checked(cursor).value
    try:
        if type(value) is int:
            if type(lookback) is not int or not 0 <= lookback <= _MAX_INTEGER:
                raise CursorInvalid()
            return parse_cursor(cursor.kind, value - lookback)
        if not isinstance(value, date):
            raise CursorInvalid()
        if not isinstance(lookback, str) or len(lookback) > 24:
            raise CursorInvalid()
        match = _INTERVAL.fullmatch(lookback)
        if match is None:
            raise CursorInvalid()
        n = int(match[1])
        unit = match[2].rstrip("s")
        # Calendar-month intervals and fractional dates deliberately excluded.
        # Their source-specific arithmetic cannot be inferred from a duration.
        if cursor.kind == "date" and unit != "day":
            raise CursorInvalid()
        seconds = n * {"second": 1, "minute": 60, "hour": 3600, "day": 86400}[unit]
        return parse_cursor(cursor.kind, (value - timedelta(seconds=seconds)).isoformat())
    except (ValueError, OverflowError):
        raise CursorInvalid() from None


@dataclass(frozen=True)
class CursorWindow:
    mode: CursorMode
    checkpoint: Cursor = field(repr=False)
    lower: Cursor = field(repr=False)
    after_group: bool = False

    @property
    def operator(self) -> Literal[">", ">="]:
        return ">" if self.mode == "incremental" or self.after_group else ">="


def plan_window(
    mode: CursorMode,
    kind: CursorKind,
    *,
    initial: object,
    previous: object | None,
    lookback: object | None = None,
) -> CursorWindow:
    """Use the reconciled lake cursor (previous), not an unchecked cache."""
    first = parse_cursor(kind, initial)
    checkpoint = first if previous is None else parse_cursor(kind, previous)
    if compare(checkpoint, first) < 0:
        raise CursorInvalid()
    if mode == "incremental" and lookback is None:
        return CursorWindow(mode, checkpoint, checkpoint)
    if mode == "merge":
        # The first read must honor the declared initial contract.  Subsequent
        # lookback is explicit, typed and does not move the high-water mark back.
        lower = _subtract(checkpoint, lookback)
        if previous is None:
            lower = first
        return CursorWindow(mode, checkpoint, lower)
    raise CursorInvalid()


@dataclass(frozen=True)
class ChunkCheckpoint:
    cursor: Cursor = field(repr=False)
    scanned_through: Cursor | None = field(repr=False)
    rows: int
    eof: bool


def check_chunk(
    window: CursorWindow,
    values: Sequence[Cursor],
    *,
    next_value: Cursor | None,
    eof: bool,
    chunk_limit: int,
) -> ChunkCheckpoint:
    """Check ordered source cursor values and the real one-row EOF sentinel.

    In particular, committing half of a tied cursor group and then reading with
    a strict lower bound could lose rows.  This conservative primitive refuses
    such a boundary instead of guessing a tie-breaker or skipping the remainder.
    A later source adaptor must supply the actual sentinel and demonstrate that
    a complete cursor group fits the bounded chunk.
    """
    if (
        window.mode not in ("incremental", "merge")
        or type(chunk_limit) is not int
        or not 1 <= chunk_limit <= 10_000_000
        or len(values) > chunk_limit
        or type(eof) is not bool
        or type(window.after_group) is not bool
        or (next_value is None) != eof
        or (not eof and len(values) != chunk_limit)
        or compare(window.checkpoint, window.lower) < 0
        or (window.mode == "incremental" and compare(window.checkpoint, window.lower) != 0)
    ):
        raise CursorInvalid()
    last: Cursor | None = None
    for value in values:
        relation = compare(value, window.lower)
        if relation < 0 or (window.operator == ">" and relation == 0):
            raise CursorInvalid()
        if last is not None:
            ordering = compare(value, last)
            if ordering < 0 or (window.mode == "incremental" and ordering == 0):
                raise CursorInvalid()
        last = value
    if next_value is not None:
        if last is None or compare(next_value, last) <= 0:
            raise CursorInvalid()
    # A lookback can find only old changes.  Never regress the checkpoint.
    checkpoint = window.checkpoint
    if last is not None and compare(last, checkpoint) > 0:
        checkpoint = _checked(last)
    return ChunkCheckpoint(
        checkpoint, _checked(last) if last is not None else None, len(values), eof
    )


def continue_window(window: CursorWindow, chunk: ChunkCheckpoint) -> CursorWindow:
    """Continue a single run after its checked chunk actually commits.

    Do not reapply the run's initial merge lookback on every chunk.  This helper
    represents scan progress separately from the cross-run high-water cursor;
    the native commit witness and durable progress protocol must be checked by
    its future caller.  No commit is performed or inferred here.
    """
    through = chunk.scanned_through
    if (
        chunk.eof is not False
        or through is None
        or type(chunk.rows) is not int
        or chunk.rows < 1
        or compare(through, window.lower) < 0
        or (window.operator == ">" and compare(through, window.lower) == 0)
        or compare(chunk.cursor, window.checkpoint) < 0
        or compare(chunk.cursor, through) < 0
    ):
        raise CursorInvalid()
    # For append, high-water and scan position coincide. For merge, scanning a
    # lookback may legitimately move through rows older than the high-water.
    return CursorWindow(window.mode, _checked(chunk.cursor), _checked(through), True)
