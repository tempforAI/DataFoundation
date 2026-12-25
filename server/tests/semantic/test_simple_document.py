"""Real policy decision for bounded pure semantic model subset."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.policy.decision import ColumnSpec, DatasetSpec, Grant, PolicyPrincipal
from datafoundation.semantic.simple_document import (
    CheckedSimpleDocument,
    DocInvalid,
    validate_simple_document,
)

TENANT = UUID(int=1)
OWNER = UUID(int=2)
DATASET = UUID(int=3)
DATE = UUID(int=4)
AMOUNT = UUID(int=5)
LINE = UUID(int=6)
NOW = datetime(2026, 1, 1, tzinfo=UTC)
CATALOG = {
    "raw.orders": CatalogEntry(
        DatasetSpec(
            TENANT,
            DATASET,
            "raw",
            "orders",
            "lake",
            (
                ColumnSpec(DATE, "day", "day", "DATE", "public", semantic_type="time"),
                ColumnSpec(
                    AMOUNT, "amount", "amount", "DECIMAL(12,2)", "internal", semantic_type="money"
                ),
                ColumnSpec(LINE, "line", "line", "VARCHAR", "public", semantic_type="category"),
            ),
        ),
        ("lake", "raw", "orders"),
    )
}
PUBLISHER = PolicyPrincipal(TENANT, "member", "web", user_id=OWNER, account_role="owner")


def _doc() -> dict[str, Any]:
    return {
        "format": 1,
        "settings": {"week_start": "monday"},
        "semantic_models": [
            {
                "key": "orders",
                "name": "Orders",
                "dataset": "raw.orders",
                "description": "Each row is one order",
                "default_time": "day",
                "dimensions": [
                    {
                        "key": "day",
                        "name": "Day",
                        "type": "time",
                        "column": "day",
                        "time": {"granularity": "day"},
                    },
                    {"key": "line", "name": "Line", "type": "categorical", "column": "line"},
                ],
                "measures": [
                    {"key": "amount", "name": "Order amount", "agg": "sum", "column": "amount"}
                ],
            }
        ],
        "metrics": [
            {
                "key": "sales",
                "name": "Sales",
                "description": "Sum of order amounts per day",
                "type": "simple",
                "type_params": {"measure": "orders.amount"},
            }
        ],
    }


def _validate(
    doc: object, *, publisher: PolicyPrincipal = PUBLISHER, grants: tuple[Grant, ...] = ()
) -> CheckedSimpleDocument:
    return validate_simple_document(
        doc,
        catalog=CATALOG,
        publisher=publisher,
        features=frozenset({"df.metric.manage"}),
        grants=grants,
        now=NOW,
    )


def test_deterministic_semantic_binding_and_fingerprint() -> None:
    doc = _doc()
    result = _validate(doc)
    assert result == _validate(doc)
    assert result.bindings[0].column_id == AMOUNT
    assert result.bindings[0].time_column_id == DATE
    changed = deepcopy(doc)
    changed["metrics"][0]["name"] = "Sales amount"
    assert _validate(changed).bindings[0].fingerprint == result.bindings[0].fingerprint
    changed["semantic_models"][0]["measures"][0]["agg"] = "avg"
    assert _validate(changed).bindings[0].fingerprint != result.bindings[0].fingerprint


def test_disallowed_hidden_source_column_is_not_revealed() -> None:
    member = replace(PUBLISHER, account_role="member")
    grant = Grant(
        TENANT,
        UUID(int=7),
        "everyone",
        None,
        "dataset",
        str(DATASET),
        frozenset({"query"}),
        column_default="visible",
        column_rules={str(AMOUNT): "hidden"},
    )
    with pytest.raises(DocInvalid, match="ref_not_found"):
        _validate(_doc(), publisher=member, grants=(grant,))


@pytest.mark.parametrize(
    "change", ["bool_version", "expression", "ratio", "certified", "unknown_ref", "wrong_grain"]
)
def test_unsupported_document_fails_closed(change: str) -> None:
    doc = _doc()
    if change == "bool_version":
        doc["format"] = True
    elif change == "expression":
        doc["semantic_models"][0]["measures"][0]["expr"] = "amount + 1"
    elif change == "ratio":
        doc["metrics"][0]["type"] = "ratio"
    elif change == "certified":
        doc["metrics"][0]["certification"] = "certified"
    elif change == "unknown_ref":
        doc["metrics"][0]["type_params"]["measure"] = "orders.other"
    elif change == "wrong_grain":
        doc["semantic_models"][0]["dimensions"][0]["time"]["granularity"] = "hour"
    with pytest.raises(DocInvalid):
        _validate(doc)
