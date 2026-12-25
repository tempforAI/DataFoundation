"""Public change-page shape, bounded opaque cursor and ordering semantics."""

from copy import deepcopy
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.pipeline.mirror_changes import ChangesPage, MirrorPageInvalid, parse_page

RECORD = str(UUID(int=1))
MEMBER = str(UUID(int=2))
NOW = "2026-01-01T01:00:00Z"


def page() -> dict[str, object]:
    return {
        "items": [
            {
                "op": "upsert",
                "id": RECORD,
                "version": 2,
                "updated_at": NOW,
                "record": {
                    "id": RECORD,
                    "object_type": "equipment",
                    "title": "synthetic",
                    "data": {"code": "fixture"},
                    "state": "",
                    "state_label": "",
                    "version": 2,
                    "created_by": MEMBER,
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": NOW,
                    "updated_by": None,
                    "unneeded_label": "not stored",
                },
            },
            {"op": "delete", "id": RECORD, "at": "2026-01-01T01:01:00Z"},
        ],
        "next_cursor": "opaque-value+abc/==",
        "has_more": True,
        "watermark": "2026-01-01T01:02:00Z",
        "new_metadata": {"v": 1},
    }


def parse(raw: object, *, previous: str | None = None, limit: int = 200) -> ChangesPage:
    return parse_page(
        raw,
        object_key="equipment",
        expected_properties=frozenset({"code", "optional"}),
        previous_cursor=previous,
        requested_limit=limit,
    )


def test_same_record_upsert_then_delete_preserve_wire_order_and_omission() -> None:
    parsed = parse(page())
    assert [item.op for item in parsed.items] == ["upsert", "delete"]
    assert parsed.items[0].record is not None
    assert parsed.items[0].record["data"] == {"code": "fixture"}
    assert "unneeded_label" not in parsed.items[0].record
    assert parsed.items[0].missing_properties == {"optional"}
    assert parsed.items[1].record is None
    assert parsed.next_cursor == "opaque-value+abc/==" and parsed.has_more


def test_never_advance_stalled_cursor_or_incomplete_page() -> None:
    raw = page()
    with pytest.raises(MirrorPageInvalid):
        parse(raw, previous="opaque-value+abc/==")
    with pytest.raises(MirrorPageInvalid):
        parse(raw, limit=1)
    with pytest.raises(MirrorPageInvalid):
        parse({**raw, "next_cursor": "opaque\x00"})
    # Legitimate no-change terminal page may return the same checkpoint.
    terminal = parse({**raw, "items": [], "has_more": False}, previous="opaque-value+abc/==")
    assert not terminal.items and not terminal.has_more


def test_wrong_identity_version_object_or_dynamic_property_fails_closed() -> None:
    raw = page()
    items = cast(list[dict[str, Any]], raw["items"])
    for changes in [
        {"id": str(UUID(int=99))},
        {"version": True},
        {"object_type": "other"},
        {"updated_at": "2026-01-01T02:00:00Z"},
        {"data": {"unknown": "never store"}},
    ]:
        bad = deepcopy(raw)
        other = cast(list[dict[str, Any]], bad["items"])
        other[0]["record"].update(changes)
        with pytest.raises(MirrorPageInvalid):
            parse(bad)
    with pytest.raises(MirrorPageInvalid):
        parse({**raw, "items": list(reversed(items))})
    with pytest.raises(MirrorPageInvalid):
        parse({**raw, "items": [items[0], items[0]]})
    with pytest.raises(MirrorPageInvalid):
        parse({**raw, "watermark": "2026-01-01T00:59:00Z"})


def test_boundary_counts_even_unknown_metadata_without_reflecting_values() -> None:
    nested: object = 0
    for _ in range(18):
        nested = [nested]
    with pytest.raises(MirrorPageInvalid, match="^mirror_page_invalid$"):
        parse({**page(), "unknown": nested})
    with pytest.raises(MirrorPageInvalid, match="^mirror_page_invalid$"):
        parse({**page(), "unknown": float("nan")})


def test_nanosecond_watermark_and_record_time_are_not_truncated() -> None:
    raw = page()
    items = cast(list[dict[str, Any]], raw["items"])
    raw["watermark"] = "2026-01-01T01:02:00.123456789Z"
    items[0]["updated_at"] = "2026-01-01T01:00:00.123456789Z"
    items[0]["record"]["updated_at"] = "2026-01-01T02:00:00.123456789+01:00"
    result = parse(raw)
    assert result.items[0].time.nanoseconds % 10**9 == 123456789
    items[0]["record"]["updated_at"] = "2026-01-01T02:00:00.123456780+01:00"
    with pytest.raises(MirrorPageInvalid):
        parse(raw)
