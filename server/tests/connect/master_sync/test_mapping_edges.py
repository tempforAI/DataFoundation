from dataclasses import replace
from uuid import uuid4

import pytest

from datafoundation.connect.master_sync.mapping import (
    FieldMapping,
    IdentityPart,
    MappingError,
    Transform,
    parse_ontology,
    validate_mapping,
)
from tests.connect.master_sync.test_master_sync import DS, OBJ, SPEC


@pytest.mark.parametrize(
    "doc",
    [
        {},
        {"format": True, "object_types": []},
        {"format": 1, "object_types": [{"key": "item", "status": "archived", "properties": []}]},
        {"format": 1, "object_types": [{"key": "item", "properties": [], "semantics": None}]},
        {
            "format": 1,
            "object_types": [
                {"key": "item", "properties": [], "semantics": {"identity": ["x", "x"]}}
            ],
        },
        {
            "format": 1,
            "object_types": [{"key": "item", "properties": [None], "semantics": {"identity": []}}],
        },
        {
            "format": 1,
            "object_types": [
                {
                    "key": "item",
                    "properties": [{"key": "x_", "type": "text"}],
                    "semantics": {"identity": []},
                }
            ],
        },
    ],
)
def test_corrupt_published_ontology(doc: object) -> None:
    with pytest.raises(MappingError):
        parse_ontology(doc, "item")


@pytest.mark.parametrize(
    "tr",
    [
        Transform("expression", {"sql": "SELECT 1"}),
        Transform("trim", {"unexpected": 1}),
        Transform("value_map", {"map": []}),
        Transform("split", {"separator": ""}),
        Transform("parse_date", {"format": ""}),
        Transform("timezone", {"timezone": "invalid/zone"}),
        Transform("timezone", {"timezone": 1}),
        Transform("concat", {"columns": [], "separator": "-"}),
    ],
)
def test_unsafe_or_malformed_transform(tr: Transform) -> None:
    with pytest.raises(MappingError):
        validate_mapping(
            replace(SPEC, fields=(FieldMapping("name", "name", transform=tr),)), DS, OBJ
        )


def test_definition_edges() -> None:
    for spec in (
        replace(SPEC, tenant_id=uuid4()),
        replace(SPEC, batch_size=501),
        replace(SPEC, identity_mode="unrecognized"),
        replace(
            SPEC, identity_mode="unique_property", identity_parts=(IdentityPart("name", "name"),)
        ),
        replace(SPEC, fields=(FieldMapping("name", "name", "constant", True),)),
        replace(SPEC, fields=(FieldMapping("name", ("code", "name")),)),
        replace(SPEC, fields=(FieldMapping("name", {"codes": "code"}),)),
        replace(SPEC, identity_parts=(IdentityPart("code", "missing"),)),
    ):
        with pytest.raises(MappingError):
            validate_mapping(spec, DS, OBJ)
    with pytest.raises(MappingError):
        validate_mapping(SPEC, DS, replace(OBJ, identity_suspended=True))
    assert validate_mapping(
        replace(SPEC, fields=(FieldMapping("name", constant="fixed", has_constant=True),)), DS, OBJ
    ).required_column_ids == {DS.columns[0].id}
    assert validate_mapping(
        replace(SPEC, filter_sql="price > 0"), DS, OBJ, filter_columns=frozenset({"price"})
    ).required_column_ids == {DS.columns[0].id, DS.columns[1].id, DS.columns[2].id}
    for engine in ("INTEGER", "DECIMAL(18,2)", "DATE", "JSON"):
        d = replace(
            DS,
            columns=(*DS.columns[:1], replace(DS.columns[1], engine_type=engine), *DS.columns[2:]),
        )
        assert validate_mapping(SPEC, d, OBJ).source_columns["name"]
    d = replace(
        DS, columns=(*DS.columns[:1], replace(DS.columns[1], engine_type="BLOB"), *DS.columns[2:])
    )
    with pytest.raises(MappingError):
        validate_mapping(SPEC, d, OBJ)
