"""Actual locked in-memory DuckDB aggregate template controls, not a lake mount."""

from dataclasses import replace
from decimal import Decimal
from uuid import UUID

import duckdb
import pytest

from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.pipeline.quality_plan import compile_quality
from datafoundation.pipeline.quality_result import RuleKind, evaluate, parse_threshold
from datafoundation.policy.decision import ColumnSpec
from tests.pipeline.test_sync_definition import ENTRY, FEATURES, NOW, PRINCIPAL, A, B

TEXT = UUID(int=40)
ENTRY_NATIVE = CatalogEntry(
    replace(
        ENTRY.dataset,
        kind="lake",
        columns=(
            ColumnSpec(A, "id", "id", "BIGINT", "public"),
            ColumnSpec(B, "amount", "amount", "DECIMAL(12,2)", "internal"),
            ColumnSpec(TEXT, "status", "status", "VARCHAR", "public"),
        ),
    ),
    ("memory", "main", "orders"),
)


@pytest.mark.parametrize(
    ("kind", "params", "expected"),
    [
        ("not_null", {"column": "amount"}, 1),
        ("unique", {"columns": ["id"]}, 1),
        ("range", {"column": "amount", "min": 0, "max": 10}, 2),
        ("range", {"column": "amount", "min": -5, "max": 0}, 2),
        ("enum", {"column": "status", "values": ["ready", "O'Reilly"]}, 1),
        ("row_count", {"min": 5}, 1),
    ],
)
def test_native_aggregate_plan(kind: RuleKind, params: dict[str, object], expected: int) -> None:
    plan = compile_quality(
        kind,
        params,
        entry=ENTRY_NATIVE,
        owner=PRINCIPAL,
        features=FEATURES,
        grants=(),
        now=NOW,
        run_on="manual",
    )
    with duckdb.connect(
        config={
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
            "enable_external_access": "false",
        }
    ) as con:
        con.execute("CREATE TABLE orders(id BIGINT,amount DECIMAL(12,2),status VARCHAR)")
        con.executemany(
            "INSERT INTO orders VALUES (?,?,?)",
            [
                (1, Decimal("5"), "ready"),
                (2, Decimal("-1"), "O'Reilly"),
                (2, Decimal("15"), "bad"),
                (3, None, None),
            ],
        )
        con.execute("SET lock_configuration=true")
        assert con.execute(
            "SELECT current_setting('enable_external_access'),current_setting('lock_configuration')"
        ).fetchone() == (False, True)
        row = con.execute(plan.query.sql, dict(plan.query.parameters)).fetchone()
        assert row == (expected, 4)
        assert (
            evaluate(
                kind,
                parse_threshold({"max_violations": 0}),
                {"violations": row[0], "total": row[1]},
            ).status
            == "fail"
        )
