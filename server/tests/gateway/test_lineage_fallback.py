"""Fail-conservative output lineage for incomplete and malformed scope shapes."""

import pytest
from sqlglot import exp, parse_one

from datafoundation.gateway import lineage
from datafoundation.policy.decision import ColumnRule


def _parse(sql: str) -> exp.Expression:
    result = parse_one(sql)
    assert isinstance(result, exp.Expression)
    return result


EXPOSED = {"sales.orders": {"id": ColumnRule.VISIBLE, "phone": ColumnRule.MASK}}
ALL_REFS = (("sales.orders", "id", "visible"), ("sales.orders", "phone", "mask"))


@pytest.mark.security
@pytest.mark.req("07:D-29")
def test_unresolvable_scope_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    query = _parse("SELECT 1")
    monkeypatch.setattr(lineage, "build_scope", lambda _root: None)
    assert lineage.describe_lineage(query, EXPOSED) == lineage.ResultLineage((True,), ALL_REFS)


@pytest.mark.security
@pytest.mark.req("07:D-29")
def test_scope_exception_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_root: exp.Expression) -> None:
        raise ValueError("incomplete scope")

    monkeypatch.setattr(lineage, "build_scope", fail)
    query = _parse("SELECT 1")
    assert lineage.describe_lineage(query, EXPOSED) == lineage.ResultLineage((True,), ALL_REFS)


@pytest.mark.security
@pytest.mark.req("07:D-29")
def test_projection_bound_conservative() -> None:
    query = exp.select(*[exp.Literal.number(i) for i in range(1025)])
    result = lineage.describe_lineage(query, EXPOSED)
    assert result.output_masks == (True,) * 1025
    assert result.referenced == ALL_REFS


@pytest.mark.security
@pytest.mark.req("07:D-29")
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT other.id FROM sales.orders",
        "SELECT orders.absent FROM sales.orders",
        "SELECT orders.* FROM sales.orders",
    ],
)
def test_unresolved_refs_fall_back(sql: str) -> None:
    result = lineage.describe_lineage(_parse(sql), EXPOSED)
    assert result.output_masks == (True,)
    assert result.referenced == ALL_REFS


@pytest.mark.security
@pytest.mark.req("07:D-29")
def test_unqualified_projection_falls_back() -> None:
    assert lineage.describe_lineage(
        _parse("SELECT id FROM sales.orders"), EXPOSED
    ).output_masks == (True,)


@pytest.mark.security
@pytest.mark.req("07:D-29")
def test_duplicate_cte_aliases_and_set_width_mismatch_are_conservative() -> None:
    query = _parse(
        "WITH x AS (SELECT orders.id AS y,orders.phone AS y FROM sales.orders) SELECT x.y FROM x"
    )
    assert lineage.describe_lineage(query, EXPOSED).output_masks == (True,)
    query = _parse("SELECT orders.id,orders.id FROM sales.orders UNION ALL SELECT 1")
    assert lineage.describe_lineage(query, EXPOSED).output_masks == (False, True)
