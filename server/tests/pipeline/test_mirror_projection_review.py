"""Synthetic metadata equality is not an independently issued approval."""

from dataclasses import replace
from uuid import UUID

import pytest

from datafoundation.bridge.mirror_source import MirrorRead, _ontology
from datafoundation.pipeline.mirror_changes import parse_page
from datafoundation.pipeline.mirror_projection_review import (
    AuthorityCandidate,
    ProjectionReviewUnavailable,
    compare_projection_candidate,
)

TENANT, MIRROR, ACTOR, RECORD = (UUID(int=n) for n in range(1, 5))


def _object() -> dict[str, object]:
    return {
        "key": "equipment",
        "status": "active",
        "visibility": "normal",
        "properties": [
            {"key": "code", "type": "text", "sensitivity": "internal"},
            {"key": "name", "type": "text", "sensitivity": "public"},
        ],
    }


def _response(*, full: bool = False, changed: bool = False) -> dict[str, object]:
    selected = _object()
    if changed:
        selected["properties"] = [{"key": "code", "type": "text", "sensitivity": "internal"}]
    objects = [selected]
    if full:
        objects.append(
            {
                "key": "other",
                "status": "active",
                "visibility": "normal",
                "properties": [{"key": "title", "type": "text"}],
            }
        )
    return {"seq": 3, "at": "2026-12-25T00:00:00Z", "doc": {"format": 1, "object_types": objects}}


def _read(response: dict[str, object], *, missing: bool = False) -> MirrorRead:
    observed = _ontology(response, "equipment")
    stamp = "2026-12-25T00:01:00Z"
    data = {"code": "sample", "name": "Synthetic"}
    if missing:
        del data["name"]
    page = parse_page(
        {
            "items": [
                {
                    "op": "upsert",
                    "id": str(RECORD),
                    "version": 1,
                    "updated_at": stamp,
                    "record": {
                        "id": str(RECORD),
                        "object_type": "equipment",
                        "title": "Synthetic",
                        "data": data,
                        "state": "",
                        "state_label": "",
                        "version": 1,
                        "created_by": None,
                        "created_at": stamp,
                        "updated_by": None,
                        "updated_at": stamp,
                    },
                }
            ],
            "next_cursor": "synthetic-next",
            "has_more": False,
            "watermark": stamp,
        },
        object_key="equipment",
        expected_properties=observed.properties,
        previous_cursor=None,
        requested_limit=1,
    )
    return MirrorRead(TENANT, MIRROR, "equipment", 3, 9, observed.digest, None, page)


def test_equal_metadata_and_complete_returned_shape_do_not_issue_approval() -> None:
    observed = _response()
    read = _read(observed)
    candidate = AuthorityCandidate(TENANT, ACTOR, 9, _response(full=True))
    review = compare_projection_candidate(
        read, observed_ontology=observed, independent_candidate=candidate
    )
    assert review.properties == {"code", "name"}
    assert review.candidate_doc_digest != review.observed_doc_digest
    assert review.returned_upserts == 1 and review.returned_row_shape_complete
    assert not review.approval_issued
    assert review.blocker == "authority_and_service_projection_not_verified"


def test_missing_returned_property_is_not_treated_as_full() -> None:
    observed = _response()
    read = _read(observed, missing=True)
    candidate = AuthorityCandidate(TENANT, ACTOR, 9, _response(full=True))
    review = compare_projection_candidate(
        read, observed_ontology=observed, independent_candidate=candidate
    )
    assert not review.returned_row_shape_complete and not review.approval_issued


def test_independent_schema_or_authz_change_refuses_comparison() -> None:
    observed = _response()
    read = _read(observed)
    candidate = AuthorityCandidate(TENANT, ACTOR, 9, _response(full=True))
    for mismatch in (
        replace(candidate, response=_response(changed=True)),
        replace(candidate, org_authz_version=10),
        replace(candidate, tenant=UUID(int=99)),
    ):
        with pytest.raises(ProjectionReviewUnavailable):
            compare_projection_candidate(
                read, observed_ontology=observed, independent_candidate=mismatch
            )
    with pytest.raises(ProjectionReviewUnavailable):
        compare_projection_candidate(
            read,
            observed_ontology=_response(full=True),
            independent_candidate=candidate,
        )


def test_same_names_changed_property_definition_not_equivalent() -> None:
    observed = _response()
    read = _read(observed)
    changed = {
        "seq": 3,
        "at": "2026-12-25T00:00:00Z",
        "doc": {
            "format": 1,
            "object_types": [
                {
                    "key": "equipment",
                    "status": "active",
                    "visibility": "normal",
                    "properties": [
                        {"key": "code", "type": "text", "sensitivity": "secret"},
                        {"key": "name", "type": "text", "sensitivity": "public"},
                    ],
                }
            ],
        },
    }
    candidate = AuthorityCandidate(TENANT, ACTOR, 9, changed)
    with pytest.raises(ProjectionReviewUnavailable):
        compare_projection_candidate(
            read, observed_ontology=observed, independent_candidate=candidate
        )


def test_empty_page_and_invalid_candidate_do_not_create_authority() -> None:
    observed = _response()
    read = _read(observed)
    no_rows = replace(read, page=replace(read.page, items=()))
    candidate = AuthorityCandidate(TENANT, ACTOR, 9, _response(full=True))
    result = compare_projection_candidate(
        no_rows, observed_ontology=observed, independent_candidate=candidate
    )
    assert result.returned_upserts == 0
    assert not result.returned_row_shape_complete and not result.approval_issued
    with pytest.raises(ProjectionReviewUnavailable):
        compare_projection_candidate(
            read,
            observed_ontology=observed,
            independent_candidate=replace(candidate, response={"seq": 3, "doc": {}}),
        )
    with pytest.raises(ProjectionReviewUnavailable):
        compare_projection_candidate(
            replace(read, ontology_seq=0),
            observed_ontology=observed,
            independent_candidate=candidate,
        )
