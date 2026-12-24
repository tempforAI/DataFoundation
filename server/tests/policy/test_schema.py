from dataclasses import replace

import pytest

from datafoundation.policy.decision import PolicyError
from datafoundation.policy.schema import ontology_shapes, validate_filter_schema
from tests.policy.test_decision import DS, NOW, A, B, P, grant


def test_ontology_shapes() -> None:
    assert ontology_shapes(None) == {}
    doc = {
        "format": 1,
        "object_types": [
            {
                "key": "items",
                "semantics": {"identity": ["a", "b"]},
                "properties": [{"key": "a"}, {"key": "b"}],
            },
            {"key": "paused", "semantics": {"identity": ["a"], "identity_suspended": True}},
            {"key": "cropped", "semantics": {"identity": ["a"]}, "properties": []},
        ],
    }
    assert ontology_shapes(doc) == {
        ("items", "record_id"): 1,
        ("items", "identity"): 2,
        ("paused", "record_id"): 1,
        ("cropped", "record_id"): 1,
    }
    for invalid in (
        {},
        {"format": 1, "object_types": [None]},
        {"format": 1, "object_types": [{"key": "x", "semantics": None}]},
        {"format": 1, "object_types": [{"key": "x", "semantics": {"identity": ["a", "a"]}}]},
        {"format": 1, "object_types": [{"key": "x", "semantics": {"identity": ["a"]}}]},
    ):
        with pytest.raises(PolicyError):
            ontology_shapes(invalid)


@pytest.mark.parametrize(
    "node",
    [
        {"col": str(A), "op": "eq", "value": {"var": "$user.attr.region"}},
        {"col": str(B), "op": "in", "value": {"var": "$user.attr.amounts"}},
        {"col": str(A), "op": "eq", "value": {"var": "$user.department"}},
        {"inherit_object": {"object": "item", "match": "record_id", "columns": [str(A)]}},
        {"not": {"all": [{"col": str(A), "op": "eq", "value": {"var": "$user.id"}}]}},
        None,
    ],
)
def test_schema_validation(node: object) -> None:
    validate_filter_schema(
        grant(row_filter=node),
        DS,
        P,
        NOW,
        attributes={"region": ("string", False), "amounts": ("number", True)},
        ontology={("item", "record_id"): 1},
    )


@pytest.mark.parametrize(
    "node",
    [
        {"col": str(A), "op": "eq", "value": {"var": "$user.attr.absent"}},
        {"col": str(A), "op": "eq", "value": {"var": "$user.attr.invalid"}},
        {"col": str(A), "op": "eq", "value": {"var": "$bad"}},
        {"col": str(A), "op": "eq", "value": {"var": 5}},
        {"col": str(A), "op": "eq", "value": {"var": "$user.attr.multi"}},
        {"col": "removed", "op": "eq", "value": 1},
        {"inherit_object": {"object": "unknown", "match": "record_id", "columns": [str(A)]}},
        {"inherit_object": None},
        {"any": []},
        {"not": None},
    ],
)
def test_schema_denies_bad_branch(node: object) -> None:
    with pytest.raises(PolicyError):
        validate_filter_schema(
            grant(row_filter=node),
            DS,
            P,
            NOW,
            attributes={"invalid": ("bogus", False), "multi": ("string", True)},
            ontology={},
        )


def test_no_app_variables_or_inherit() -> None:
    g = grant(subject_type="app", subject_ref="dummy")
    for node in (
        {"col": str(A), "op": "eq", "value": {"var": "$user.id"}},
        {"inherit_object": {"object": "item", "match": "record_id", "columns": [str(A)]}},
    ):
        with pytest.raises(PolicyError):
            validate_filter_schema(
                replace(g, row_filter=node),
                DS,
                P,
                NOW,
                attributes={},
                ontology={("item", "record_id"): 1},
            )
