from uuid import uuid4

import duckdb
import pytest
from sqlglot import exp

from datafoundation.policy.decision import ColumnSpec, PolicyError
from datafoundation.policy.masking import default_mask, mask_expression


@pytest.mark.parametrize(
    ("fn", "value", "expected"),
    [
        ("mask_text", "ABC123", "A****3"),
        ("mask_text", "AB", "**"),
        ("mask_phone", "13812341234", "138****1234"),
        ("mask_phone", "12", "**"),
        ("mask_id", "110101199001011234", "110***********1234"),
        ("mask_bank", "6222021234567890123", "****0123"),
        ("mask_name", "欧阳娜娜", "欧***"),
        ("mask_name", "李", "*"),
        ("mask_address", "上海市浦东新区", "上海市****"),
        ("mask_email", "zhangsan@example.com", "z*******@example.com"),
        ("mask_email", "x@y@z.com", "x**@z.com"),
        ("mask_email", "@foo", "@foo"),
        ("mask_email", "abc", "a*c"),
        ("mask_money_band", -5, "<0"),
        ("mask_money_band", 12345.6, "1万–10万"),
        ("mask_money_band", 999.99, "0–1千"),
        ("mask_money_band", 10000000, "≥1000万"),
        ("mask_year", "1990-05-01", "1990"),
        ("mask_null", "secret", None),
        ("mask_text", None, None),
        ("mask_text", "", ""),
    ],
)
def test_mask_expression(fn: str, value: object, expected: str | None) -> None:
    col = ColumnSpec(uuid4(), "value", "value", "VARCHAR", "masked", fn)
    query = exp.select(mask_expression(col)).from_("sample __src").sql(dialect="duckdb")
    with duckdb.connect() as db:
        if fn == "mask_money_band":
            db.execute("create table sample(value double)")
        else:
            db.execute("create table sample(value varchar)")
        db.execute("insert into sample values (?)", [value])
        assert db.execute(query).fetchall() == [(expected,)]


def test_mask_defaults_and_invalid() -> None:
    assert default_mask("VARCHAR", "email") == "mask_email"
    assert default_mask("BOOLEAN") == "mask_null"
    assert default_mask("STRUCT(x VARCHAR)") == "mask_null"
    assert default_mask("VARCHAR") == "mask_text"
    with pytest.raises(PolicyError):
        mask_expression(ColumnSpec(uuid4(), "v", "v", "VARCHAR", "masked", "evil"))
    expr = mask_expression(ColumnSpec(uuid4(), "v", 'x";drop table sample;--', "VARCHAR", "masked"))
    assert all(c.name == 'x";drop table sample;--' for c in expr.find_all(exp.Column))
