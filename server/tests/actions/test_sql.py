from __future__ import annotations

import pytest

from datafoundation.actions.params import ActionFailure
from datafoundation.actions.sql import TableShape, bind_postgres, parse_action, preview_select

SHAPE = TableShape(
    "sales", "orders", frozenset({"id", "status", "amount"}), ("id",), engine="InnoDB"
)
PARAMS = {
    "properties": {
        "id": {"type": "integer"},
        "ids": {"type": "array"},
        "status": {"type": "string"},
    }
}


@pytest.mark.req("06:C-31")
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM sales.orders",
        "UPDATE sales.orders SET status=:status",
        "UPDATE sales.orders SET status=:status WHERE id=:id OR amount=1",
        "UPDATE sales.orders SET status=:status WHERE amount=:id",
        "UPDATE sales.orders SET status=pg_sleep(1) WHERE id=:id",
        "UPDATE sales.orders SET status=:missing WHERE id=:id",
        "UPDATE sales.orders SET id=:id WHERE id=:id",
        "UPDATE sales.orders SET status=:status WHERE id IN (SELECT id FROM sales.orders)",
        "UPDATE sales.orders SET status=:status WHERE id=:id RETURNING *",
        "UPDATE sales.orders SET status=:status WHERE id=:id; DELETE FROM sales.orders",
        "UPDATE sales.orders SET status=:status WHERE id=:id -- comment",
        "UPDATE sales.orders SET status=:status FROM sales.other WHERE id=:id",
        "DELETE FROM sales.other WHERE id=:id",
        "INSERT INTO sales.orders VALUES (:id,:status)",
        "INSERT INTO sales.orders(id,status) VALUES (:id,:status),(:id,:status)",
        "INSERT INTO sales.orders(id,status) VALUES (:id,:status) ON CONFLICT DO NOTHING",
    ],
)
def test_forbidden_sql(sql: str) -> None:
    with pytest.raises(ActionFailure, match="action_sql_forbidden"):
        parse_action(sql, "postgresql", "sales.orders", SHAPE, PARAMS)


@pytest.mark.req("06:C-31")
def test_bound_postgres_preview_and_array() -> None:
    plan = parse_action(
        "UPDATE sales.orders SET status=:status WHERE id=:id AND amount IS NOT NULL;",
        "postgresql",
        "sales.orders",
        SHAPE,
        PARAMS,
    )
    sql, values = bind_postgres(plan.statement, {"status": "a';DROP", "id": 1})
    assert "DROP" not in sql and values == ("a';DROP", 1)
    assert sql.startswith("UPDATE") and "$1" in sql
    query, args = preview_select(plan, {"id": 1})
    assert "FOR UPDATE" in query and "LIMIT 21" in query and args == (1,)
    delete = parse_action(
        "DELETE FROM sales.orders WHERE id IN (:ids)", "postgresql", "sales.orders", SHAPE, PARAMS
    )
    sql, args = bind_postgres(delete.statement, {"ids": [1, 2]})
    assert "$1, $2" in sql and args == (1, 2)
    with pytest.raises(ActionFailure, match="action_no_rows_matched"):
        bind_postgres(delete.statement, {"ids": []})
    insert = parse_action(
        "INSERT INTO sales.orders(id,status) VALUES (:id,:status)",
        "postgresql",
        "sales.orders",
        SHAPE,
        PARAMS,
    )
    assert bind_postgres(insert.statement, {"id": 1, "status": "new"})[1] == (1, "new")
    with pytest.raises(ActionFailure):
        preview_select(insert, {})
    with pytest.raises(ActionFailure):
        bind_postgres(insert.statement, {"id": 1})
    bounded = parse_action(
        "UPDATE sales.orders SET amount=-1 WHERE amount > 1",
        "postgresql",
        "sales.orders",
        SHAPE,
        PARAMS,
        "bounded",
    )
    assert bounded.kind == "update"


@pytest.mark.req("06:C-31")
def test_shape_rejections_and_safe_value_functions() -> None:
    for shape in (
        TableShape("pg_catalog", "orders", SHAPE.columns, SHAPE.primary_key),
        TableShape("sales", "orders", SHAPE.columns, (), engine="InnoDB"),
        TableShape("sales", "orders", SHAPE.columns, SHAPE.primary_key, base_table=False),
    ):
        with pytest.raises(ActionFailure):
            parse_action(
                "DELETE FROM sales.orders WHERE id=:id", "postgresql", "sales.orders", shape, PARAMS
            )
    mysql = TableShape("sales", "orders", SHAPE.columns, SHAPE.primary_key, engine="MyISAM")
    with pytest.raises(ActionFailure):
        parse_action(
            "DELETE FROM sales.orders WHERE id=:id", "mysql", "sales.orders", mysql, PARAMS
        )
    assert (
        parse_action(
            "UPDATE sales.orders SET status=COALESCE(:status,status) WHERE id=:id",
            "postgresql",
            "sales.orders",
            SHAPE,
            PARAMS,
        ).kind
        == "update"
    )
