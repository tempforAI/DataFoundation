"""Actual gateway validation for strict first exact model lineage."""

from uuid import uuid4

import pytest

from datafoundation.engine.lake_sync_append import LakeTarget
from datafoundation.pipeline.model_graph import ModelGraphInvalid
from datafoundation.pipeline.model_projection import DirectModelPlan, prepare_direct_model
from tests.pipeline.test_model_analysis import CATALOG
from tests.pipeline.test_sync_definition import FEATURES, NOW, PRINCIPAL, SOURCE, TENANT, A, B


def plan(sql: str) -> DirectModelPlan:
    return prepare_direct_model(
        sql,
        layer="dwd",
        materialization="table",
        catalog=CATALOG,
        owner=PRINCIPAL,
        features=FEATURES,
        grants=(),
        now=NOW,
        target=LakeTarget(TENANT, SOURCE, "orders", 1, 2, uuid4()),
        snapshot_id=3,
    )


def test_exact_lineage_direct_aliases() -> None:
    actual = plan("SELECT o.id AS order_id, o.amount AS order_amount FROM raw.orders o")
    assert tuple(c.name for c in actual.columns) == ("order_id", "order_amount")
    assert tuple(c.source_column_id for c in actual.columns) == (A, B)
    assert actual.columns[1].sensitivity == "internal"
    assert actual.rewritten.max_rows == 1


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id,id FROM raw.orders",
        "SELECT id+1 AS id FROM raw.orders",
        "SELECT id FROM raw.orders WHERE id>0",
        "SELECT id FROM raw.orders LIMIT 1",
        "SELECT * FROM raw.orders",
    ],
)
def test_unproved_projection_rejected(sql: str) -> None:
    with pytest.raises(ModelGraphInvalid):
        plan(sql)
