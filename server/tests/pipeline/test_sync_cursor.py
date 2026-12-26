"""Deterministic cursor contract; no lake, source or authorization substitute."""

from datetime import UTC, datetime
from typing import cast

import pytest

from datafoundation.pipeline.sync_cursor import (
    Cursor,
    CursorInvalid,
    CursorKind,
    check_chunk,
    compare,
    continue_window,
    parse_cursor,
    plan_window,
)


@pytest.mark.parametrize(
    ("kind", "raw", "encoded"),
    [
        ("integer", -(2**63), "-9223372036854775808"),
        ("integer", "9223372036854775807", "9223372036854775807"),
        ("date", "2024-02-29", "2024-02-29"),
        ("timestamp", "2024-11-03 01:30:00.123456", "2024-11-03T01:30:00.123456"),
        ("timestamptz", "2024-11-03T01:30:00-04:00", "2024-11-03T01:30:00-04:00"),
    ],
)
def test_lossless_cursor(kind: CursorKind, raw: object, encoded: str) -> None:
    assert parse_cursor(kind, raw).encoded() == encoded


@pytest.mark.parametrize(
    ("kind", "raw"),
    [
        ("integer", True),
        ("integer", 2**63),
        ("integer", "01"),
        ("integer", "1\n"),
        ("date", "2025-02-29"),
        ("date", "2024-1-1"),
        ("timestamp", "2024-11-03T01:30:00Z"),
        ("timestamptz", "2024-11-03T01:30:00"),
        ("timestamptz", "2024-01-01T00:00:00+01:99"),
        ("timestamptz", "2024-01-01T00:00:00-00:00"),
        ("timestamp", "2024-01-01T00:00:00.1234567"),
        ("timestamp", "2024-01-01T00:00:00\x00"),
        ("uuid", "00000000-0000-0000-0000-000000000001"),
    ],
)
def test_no_ambiguous_or_unsupported_cursor(kind: str, raw: object) -> None:
    with pytest.raises(CursorInvalid, match="^sync_cursor_invalid$"):
        parse_cursor(cast(CursorKind, kind), raw)


def test_compare_typed_numbers_and_source_temporal_values() -> None:
    assert compare(parse_cursor("integer", "9"), parse_cursor("integer", "10")) == -1
    wall = parse_cursor("timestamp", "2024-11-03T01:30:00")
    assert wall.value == datetime(2024, 11, 3, 1, 30)
    early = parse_cursor("timestamptz", "2024-11-03T01:30:00-04:00")
    late = parse_cursor("timestamptz", "2024-11-03T01:30:00-05:00")
    assert compare(early, late) == -1
    assert late.value == datetime(2024, 11, 3, 6, 30, tzinfo=UTC)
    with pytest.raises(CursorInvalid):
        compare(early, wall)
    with pytest.raises(CursorInvalid):
        compare(Cursor("integer", True), parse_cursor("integer", 1))


def test_incremental_is_strict_without_lookback() -> None:
    w = plan_window("incremental", "integer", initial="0", previous="9")
    assert (w.operator, w.lower.encoded()) == (">", "9")
    with pytest.raises(CursorInvalid):
        plan_window("incremental", "integer", initial=0, previous=9, lookback=0)
    with pytest.raises(CursorInvalid):
        plan_window("incremental", "integer", initial=10, previous=9)


def test_merge_lookback_is_fixed_and_wall_clock_preserving() -> None:
    w = plan_window(
        "merge",
        "timestamp",
        initial="2024-01-01T00:00:00",
        previous="2024-03-10T03:00:00",
        lookback="10 minutes",
    )
    assert (w.operator, w.lower.encoded()) == (">=", "2024-03-10T02:50:00")
    first = plan_window("merge", "integer", initial=10, previous=None, lookback=3)
    later = plan_window("merge", "integer", initial=10, previous=12, lookback=3)
    assert first.lower.encoded() == "10" and later.lower.encoded() == "9"
    with pytest.raises(CursorInvalid):
        plan_window(
            "merge", "timestamp", initial="2024-01-01T00:00:00", previous=None, lookback="1 month"
        )
    with pytest.raises(CursorInvalid):
        plan_window("merge", "date", initial="2024-01-01", previous=None, lookback="1 hour")
    with pytest.raises(CursorInvalid):
        plan_window("merge", "integer", initial=-(2**63), previous=None, lookback=1)


def test_checkpoint_requires_real_sentinel_and_preserves_high_water() -> None:
    w = plan_window("incremental", "integer", initial=0, previous=9)
    a, b, c = [parse_cursor("integer", value) for value in (10, 11, 12)]
    first = check_chunk(w, [a, b], next_value=c, eof=False, chunk_limit=2)
    assert (first.cursor.encoded(), first.rows, first.eof) == ("11", 2, False)
    final = check_chunk(w, [], next_value=None, eof=True, chunk_limit=2)
    assert (final.cursor.encoded(), final.rows, final.eof) == ("9", 0, True)
    for rows, sentinel, eof in [
        ([a, a], b, False),
        ([b, a], c, False),
        ([a, b], b, False),
        ([a], None, False),
        ([], c, False),
        ([a, b], c, True),
        ([parse_cursor("integer", 9)], None, True),
    ]:
        with pytest.raises(CursorInvalid):
            check_chunk(w, rows, next_value=sentinel, eof=eof, chunk_limit=2)
    merge = plan_window("merge", "integer", initial=0, previous=20, lookback=5)
    old = [parse_cursor("integer", x) for x in (15, 15, 17)]
    result = check_chunk(merge, old, next_value=None, eof=True, chunk_limit=3)
    assert result.cursor.encoded() == "20"
    with pytest.raises(CursorInvalid):
        check_chunk(merge, old, next_value=old[-1], eof=False, chunk_limit=3)


def test_merge_continuation_uses_scan_position_not_repeated_lookback() -> None:
    w = plan_window("merge", "integer", initial=0, previous=20, lookback=5)
    a, b, c, d = [parse_cursor("integer", x) for x in (15, 16, 17, 20)]
    checked = check_chunk(w, [a, b], next_value=c, eof=False, chunk_limit=2)
    assert checked.cursor.encoded() == "20"
    following = continue_window(w, checked)
    assert (following.operator, following.lower.encoded()) == (">", "16")
    assert following.checkpoint.encoded() == "20"
    with pytest.raises(CursorInvalid):
        check_chunk(following, [b], next_value=None, eof=True, chunk_limit=2)
    final = check_chunk(following, [c, d], next_value=None, eof=True, chunk_limit=2)
    assert final.cursor.encoded() == "20"
    with pytest.raises(CursorInvalid):
        continue_window(following, final)
