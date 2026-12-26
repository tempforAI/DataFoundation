"""Ordinary pure mirror plan fixtures; no current source/lake IO or publication."""

import hashlib
import json
from dataclasses import replace
from decimal import Decimal
from uuid import UUID

import pytest

from datafoundation.bridge.mirror_source import MirrorRead
from datafoundation.pipeline.mirror_changes import _instant, parse_page
from datafoundation.pipeline.mirror_plan import (
    ApprovedProjection,
    DeleteIntent,
    KnownRecord,
    MirrorPlanInvalid,
    UpsertIntent,
    build_shape,
    plan_page,
)

TENANT = UUID(int=1)
MIRROR = UUID(int=2)
ID = UUID(int=3)
STAMP = "2026-12-25T00:00:00.123456789Z"
LATER = "2026-12-25T00:00:01.123456789Z"
PROPERTIES = frozenset({"code", "amount", "age"})


def _doc() -> dict[str, object]:
    return {
        "format": 1,
        "object_types": [
            {
                "key": "equipment",
                "status": "active",
                "visibility": "normal",
                "properties": [
                    {"key": "code", "type": "text", "required": True, "sensitivity": "internal"},
                    {"key": "amount", "type": "number", "decimals": 0, "sensitivity": "public"},
                    {"key": "age", "type": "age"},
                ],
            }
        ],
    }


def _approved(doc: dict[str, object]) -> ApprovedProjection:
    # Synthetic independent expected full schema/property proof, not inferred
    # from the possibly permission-trimmed observed data.
    digest = hashlib.sha256(
        json.dumps(
            doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).digest()
    return ApprovedProjection(TENANT, MIRROR, "equipment", 1, digest, PROPERTIES)


def _raw(
    *, omitted: bool = False, delete: bool = False, values: dict[str, object] | None = None
) -> dict[str, object]:
    data: dict[str, object] = {"code": "sample", "amount": 123, "age": None}
    if values is not None:
        data.update(values)
    if omitted:
        del data["age"]
    items: list[dict[str, object]] = [
        {
            "op": "upsert",
            "id": str(ID),
            "version": 9,
            "updated_at": STAMP,
            "record": {
                "id": str(ID),
                "object_type": "equipment",
                "title": "Synthetic",
                "data": data,
                "state": "",
                "state_label": "",
                "version": 9,
                "created_by": None,
                "created_at": STAMP,
                "updated_by": None,
                "updated_at": STAMP,
            },
        }
    ]
    if delete:
        items.append({"op": "delete", "id": str(ID), "at": LATER})
    return {"items": items, "next_cursor": "next-opaque", "has_more": False, "watermark": LATER}


def _read(approved: ApprovedProjection, raw: dict[str, object]) -> MirrorRead:
    page = parse_page(
        raw,
        object_key=approved.object_key,
        expected_properties=approved.properties,
        previous_cursor="old-opaque",
        requested_limit=2,
    )
    return MirrorRead(
        TENANT, MIRROR, approved.object_key, 1, 8, approved.doc_digest, "old-opaque", page
    )


def test_complete_typed_row_and_explicit_ordered_delete_intent() -> None:
    doc = _doc()
    approved = _approved(doc)
    shape = build_shape(doc, approved)
    assert (shape.namespace, shape.table) == ("zens", "equipment")
    assert {c.key: c.sensitivity for c in shape.columns} == {
        "code": "internal",
        "amount": "public",
        "age": "secret",
    }
    observed = _read(approved, _raw(delete=True))
    intent = plan_page(observed, shape, {ID: None})
    assert intent.cursor_before == "old-opaque"
    assert intent.cursor_after_candidate == "next-opaque"
    upsert, delete = intent.events
    assert isinstance(upsert, UpsertIntent) and isinstance(delete, DeleteIntent)
    assert upsert.row.id == ID and upsert.row.version == 9
    assert dict(upsert.row.values) == {"code": "sample", "amount": Decimal(123), "age": None}
    assert upsert.row.updated_at.nanoseconds % 10**9 == 123456789
    assert delete.id == ID and delete.at > upsert.row.updated_at
    assert delete.old == KnownRecord(9, upsert.row.updated_at)
    assert observed.previous_cursor == "old-opaque"  # not committed or modified


def test_missing_property_or_unknown_old_state_rejects_whole_page() -> None:
    doc = _doc()
    approved = _approved(doc)
    shape = build_shape(doc, approved)
    with pytest.raises(MirrorPlanInvalid):
        plan_page(_read(approved, _raw(omitted=True, delete=True)), shape, {ID: None})
    with pytest.raises(MirrorPlanInvalid):
        plan_page(_read(approved, _raw()), shape, {})
    observed = _read(approved, _raw())
    with pytest.raises(MirrorPlanInvalid):
        plan_page(observed, shape, {ID: KnownRecord(9, observed.page.items[0].time)})
    with pytest.raises(MirrorPlanInvalid):
        plan_page(replace(observed, ontology_seq=2), shape, {ID: None})


def test_shape_requires_complete_current_published_approval() -> None:
    doc = _doc()
    approved = _approved(doc)
    with pytest.raises(MirrorPlanInvalid):
        build_shape(doc, replace(approved, properties=frozenset({"code", "amount"})))
    with pytest.raises(MirrorPlanInvalid):
        replace(approved, ontology_seq=0)
    with pytest.raises(MirrorPlanInvalid):
        build_shape(doc, replace(approved, doc_digest=bytes(32)))


def _custom_doc(fields: list[dict[str, object]], *, status: str = "active") -> dict[str, object]:
    return {
        "format": 1,
        "object_types": [
            {
                "key": "equipment",
                "status": status,
                "visibility": "normal",
                "properties": fields,
            }
        ],
    }


@pytest.mark.parametrize(
    "field",
    [
        {"key": "code", "type": "date"},
        {"key": "code", "type": "number", "decimals": 2},
        {"key": "code", "type": "text", "required": "yes"},
        {"key": "code", "type": "text", "sensitivity": "unknown"},
        {"key": "id", "type": "text"},
    ],
)
def test_unproved_shape_is_not_coerced(field: dict[str, object]) -> None:
    doc = _custom_doc([field])
    approved = _approved(doc)
    with pytest.raises(MirrorPlanInvalid):
        build_shape(doc, replace(approved, properties=frozenset({str(field["key"])})))


def test_archived_object_and_classifications() -> None:
    fields: list[dict[str, object]] = [
        {"key": "code", "type": "text", "sensitivity": "masked"},
        {"key": "amount", "type": "number", "decimals": 0, "sensitivity": "secret"},
        {"key": "age", "type": "age"},
    ]
    doc = _custom_doc(fields)
    shape = build_shape(doc, _approved(doc))
    assert {c.key: c.sensitivity for c in shape.columns} == {
        "code": "masked",
        "amount": "secret",
        "age": "secret",
    }
    archived = _custom_doc(fields, status="archived")
    with pytest.raises(MirrorPlanInvalid):
        build_shape(archived, _approved(archived))


@pytest.mark.parametrize(
    "values",
    [{"code": None}, {"code": 5}, {"amount": 1.5}, {"age": -1}],
)
def test_type_or_required_value_failure_rejects_entire_page(values: dict[str, object]) -> None:
    doc = _doc()
    approved = _approved(doc)
    shape = build_shape(doc, approved)
    with pytest.raises(MirrorPlanInvalid):
        plan_page(_read(approved, _raw(values=values)), shape, {ID: None})


def test_existing_version_requires_newer_version_and_time_and_accepts_integer_age() -> None:
    doc = _doc()
    approved = _approved(doc)
    shape = build_shape(doc, approved)
    observed = _read(approved, _raw(values={"age": 30}))
    prior_time = _instant("2026-12-25T00:00:00.000000001Z")
    previous = KnownRecord(8, prior_time)
    accepted = plan_page(observed, shape, {ID: previous})
    upsert = accepted.events[0]
    assert isinstance(upsert, UpsertIntent)
    assert upsert.old == previous and dict(upsert.row.values)["age"] == 30
    with pytest.raises(MirrorPlanInvalid):
        plan_page(observed, shape, {ID: KnownRecord(10, prior_time)})


def test_no_rows_is_prospective_only() -> None:
    doc = _doc()
    approved = _approved(doc)
    shape = build_shape(doc, approved)
    empty = _read(
        approved, {"items": [], "next_cursor": "new-opaque", "has_more": False, "watermark": LATER}
    )
    intent = plan_page(empty, shape, {})
    assert not intent.events and intent.cursor_before == "old-opaque"
    assert intent.cursor_after_candidate == "new-opaque"


def test_cell_bound_is_lower_than_page_bound_and_discarded() -> None:
    doc = _doc()
    approved = _approved(doc)
    shape = build_shape(doc, approved)
    read = _read(approved, _raw(values={"code": "x" * (64 * 1024 + 1)}))
    with pytest.raises(MirrorPlanInvalid):
        plan_page(read, shape, {ID: None})


def test_unknown_or_changed_object_shape_rejects() -> None:
    doc = _doc()
    approved = _approved(doc)
    with pytest.raises(MirrorPlanInvalid):
        replace(approved, tenant=UUID(int=0))
    with pytest.raises(MirrorPlanInvalid):
        replace(approved, object_key="raw.orders")
    with pytest.raises(MirrorPlanInvalid):
        replace(approved, properties=frozenset({"bad__column"}))
    with pytest.raises(MirrorPlanInvalid):
        build_shape({"format": 2}, approved)
    absent = {"format": 1, "object_types": []}
    with pytest.raises(MirrorPlanInvalid):
        build_shape(absent, _approved(absent))


def test_invalid_old_version_witness_cannot_be_used() -> None:
    with pytest.raises(MirrorPlanInvalid):
        KnownRecord(0, _instant(STAMP))
