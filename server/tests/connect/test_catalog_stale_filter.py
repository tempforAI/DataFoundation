"""Stale filtering of already-projected catalog metadata through the original GET.

The C17 session/projection fixture supplies only synthetic DatasetRead objects.
This is not evidence of database policy, grants, or a real dataset connection.
Unexpected transaction reads, writes, and clocks are rejected, not simulated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI, Request

from datafoundation.connect import catalog_read as read
from datafoundation.connect import catalog_routes as routes
from datafoundation.tenancy.principal import Principal
from tests.connect.test_catalog_keyword_ranking import NOW, CatalogFixture, P, dataset
from tests.connect.test_catalog_keyword_ranking import catalog as catalog


@dataclass
class ObservedCatalog:
    fixture: CatalogFixture
    calls: list[dict[str, Any]]


@pytest.fixture
def observed(catalog: CatalogFixture, monkeypatch: pytest.MonkeyPatch) -> ObservedCatalog:
    calls: list[dict[str, Any]] = []
    original = catalog.catalog.list

    async def record(principal: Principal, **kwargs: Any) -> read.DatasetList:
        assert principal == P
        calls.append(dict(kwargs))
        return await original(principal, **kwargs)

    async def unexpected(sql: str, *args: Any) -> Any:
        raise AssertionError("projected catalog filtering must not read, write, or query a clock")

    monkeypatch.setattr(catalog.catalog, "list", record)
    monkeypatch.setattr(catalog.tx, "fetch", unexpected)
    monkeypatch.setattr(catalog.tx, "fetchval", unexpected)
    monkeypatch.setattr(catalog.tx, "execute", unexpected)
    return ObservedCatalog(catalog, calls)


def projected(
    number: int, full_name: str, stale: bool, *, updated_minutes: int = 0
) -> read.DatasetRead:
    item = dataset(number, full_name, "Inventory")
    loaded = NOW - timedelta(days=1 if stale else 120)
    item.created_at = loaded
    item.updated_at = NOW - timedelta(minutes=updated_minutes)
    item.freshness = read.CatalogFreshness(
        last_loaded_at=loaded,
        last_snapshot_id=None,
        stale=stale,
    )
    # Match an existing cause of the projected flag, not a fabricated age rule.
    item.upstream_deleted = stale
    return item


def page(observed: ObservedCatalog, params: dict[str, Any] | None = None) -> read.DatasetList:
    fixture = observed.fixture
    before_projection = fixture.catalog.projection_reads
    before_calls = len(observed.calls)
    if params is None:
        response = fixture.http.get("/api/v1/datasets")
    else:
        response = fixture.http.get("/api/v1/datasets", params=params)
    assert response.status_code == 200
    assert fixture.catalog.projection_reads == before_projection + 1
    assert len(observed.calls) == before_calls + 1
    assert fixture.tx.action_reads == 0
    if params is None or "stale" not in params:
        assert "stale" not in observed.calls[-1]
    else:
        assert observed.calls[-1].get("stale") is (params["stale"] == "true")
    result = read.DatasetList.model_validate(response.json())
    assert result.model_dump(mode="json") == response.json()
    return result


@pytest.mark.parametrize(
    ("wire", "sort", "names"),
    [
        ("true", "full_name", ["raw.beta", "raw.charlie", "raw.echo", "raw.hotel"]),
        ("false", "full_name", ["raw.alpha", "raw.delta", "raw.foxtrot", "raw.golf"]),
        ("true", "-updated_at", ["raw.beta", "raw.echo", "raw.charlie", "raw.hotel"]),
        ("false", "-updated_at", ["raw.foxtrot", "raw.delta", "raw.alpha", "raw.golf"]),
    ],
    ids=["marked-name", "unmarked-name", "marked-updated", "unmarked-updated"],
)
def test_stale_filter_counts_before_sort_and_page(
    observed: ObservedCatalog, wire: str, sort: str, names: list[str]
) -> None:
    rows = [
        projected(10, "raw.alpha", False, updated_minutes=20),
        projected(11, "raw.beta", True, updated_minutes=3),
        projected(12, "raw.charlie", True, updated_minutes=15),
        projected(13, "raw.delta", False, updated_minutes=7),
        projected(14, "raw.echo", True, updated_minutes=3),
        projected(15, "raw.foxtrot", False, updated_minutes=5),
        projected(16, "raw.golf", False, updated_minutes=30),
        projected(17, "raw.hotel", True, updated_minutes=25),
    ]
    observed.fixture.catalog.projected = [
        rows[7],
        rows[0],
        rows[6],
        rows[2],
        rows[4],
        rows[5],
        rows[1],
        rows[3],
    ]
    by_name = {item.full_name: item for item in rows}
    returned: list[str] = []
    for offset, expected in ((0, names[:2]), (2, names[2:]), (4, [])):
        result = page(observed, {"stale": wire, "sort": sort, "limit": 2, "offset": offset})
        assert result.total == 4
        assert [item.full_name for item in result.items] == expected
        assert result.items == [by_name[name] for name in expected]
        assert all(item.freshness.stale is (wire == "true") for item in result.items)
        returned.extend(item.full_name for item in result.items)
        observed.fixture.catalog.projected.reverse()
    assert returned == names and len(set(returned)) == 4
    assert observed.fixture.catalog.projection_reads == len(observed.calls) == 3


@pytest.mark.parametrize(
    ("wire", "names"),
    [
        ("true", ["raw.alpha", "raw.beta"]),
        ("false", ["raw.charlie", "raw.delta"]),
    ],
    ids=["marked", "unmarked"],
)
def test_stale_intersects_existing_filters_without_changing_sort_or_total(
    observed: ObservedCatalog, wire: str, names: list[str]
) -> None:
    rows = [
        projected(10, "raw.alpha", True, updated_minutes=1),
        projected(11, "raw.beta", True, updated_minutes=2),
        projected(12, "raw.charlie", False, updated_minutes=1),
        projected(13, "raw.delta", False, updated_minutes=2),
        projected(14, "raw.echo", wire == "true"),
        projected(15, "raw.foxtrot", wire == "true"),
        projected(16, "raw.golf", wire == "true"),
    ]
    for item in rows:
        item.quality_status = "warn"
    rows[1].label = "Preinventory"
    rows[3].label = "Preinventory"
    rows[4].label = "Other"
    rows[5].quality_status = "failed"
    rows[6].owner = read.CatalogMember(id=UUID(int=4), name="Another synthetic owner")
    observed.fixture.catalog.projected = list(reversed(rows))
    params: dict[str, Any] = {
        "stale": wire,
        "q": "inventory",
        "space": "raw",
        "kind": "lake",
        "quality_status": "warn",
        "owner_id": str(P.user_id),
        "limit": 1,
        "sort": "-updated_at",
    }
    by_name = {item.full_name: item for item in rows}
    for offset, expected in ((0, names[:1]), (1, names[1:]), (2, [])):
        result = page(observed, {**params, "offset": offset})
        assert result.total == 2
        assert [item.full_name for item in result.items] == expected
        assert result.items == [by_name[name] for name in expected]
    for mismatch in ({"space": "curated"}, {"kind": "api"}):
        result = page(observed, {**params, **mismatch})
        assert result.total == 0 and result.items == []
    assert observed.fixture.catalog.projection_reads == len(observed.calls) == 5


def test_omitted_stale_keeps_original_route_arguments_and_full_projection(
    observed: ObservedCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = projected(10, "raw.alpha", True)
    second = projected(11, "raw.beta", False)
    observed.fixture.catalog.projected = [second, first]
    result = page(observed)
    assert result == read.DatasetList(items=[first, second], total=2)
    assert observed.calls == [
        {
            "space": None,
            "kind": None,
            "q": "",
            "quality_status": None,
            "owner_id": None,
            "limit": 50,
            "offset": 0,
            "sort": "full_name",
        }
    ]
    assert tuple(observed.calls[0]) == (
        "space",
        "kind",
        "q",
        "quality_status",
        "owner_id",
        "limit",
        "offset",
        "sort",
    )
    assert observed.fixture.catalog.projection_reads == 1

    # The original direct-call contract also accepts a minimal Request scope.
    # Count this separately from the one normal ASGI GET above.
    app = FastAPI()
    app.state.db = observed.fixture.catalog.db
    request = Request({"type": "http", "app": app})
    request.state.principal = P

    def unexpected_query(_request: Request) -> Any:
        raise AssertionError("omitting stale must not inspect a Request query string")

    with monkeypatch.context() as direct_patch:
        direct_patch.setattr(Request, "query_params", property(unexpected_query))
        direct = observed.fixture.http.run(routes.list_datasets(request))
    assert direct == result
    assert observed.calls[1:] == observed.calls[:1]
    assert observed.fixture.catalog.projection_reads == len(observed.calls) == 2
    assert observed.fixture.tx.action_reads == 0


@pytest.mark.parametrize(
    "wire",
    ["", "True", "False", "1", "0", "null", " true", "false "],
    ids=["empty", "title-true", "title-false", "one", "zero", "null", "leading", "trailing"],
)
def test_invalid_stale_is_original_validation_error_before_projection(
    observed: ObservedCatalog, wire: str
) -> None:
    observed.fixture.catalog.projected = [projected(10, "raw.alpha", False)]
    response = observed.fixture.http.get("/api/v1/datasets", params={"stale": wire})
    assert response.status_code == 422
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == "validation_failed"
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    assert observed.calls == []
    assert observed.fixture.catalog.projection_reads == observed.fixture.tx.action_reads == 0


@pytest.mark.parametrize(
    "values",
    [("true", "true"), ("false", "false"), ("true", "false"), ("false", "true")],
    ids=["both-true", "both-false", "true-false", "false-true"],
)
def test_repeated_stale_is_not_last_value_wins(
    observed: ObservedCatalog, values: tuple[str, str]
) -> None:
    observed.fixture.catalog.projected = [projected(10, "raw.alpha", True)]
    response = observed.fixture.http.get(
        "/api/v1/datasets", params=[("stale", values[0]), ("stale", values[1])]
    )
    assert response.status_code == 422
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == "validation_failed"
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    assert observed.calls == []
    assert observed.fixture.catalog.projection_reads == observed.fixture.tx.action_reads == 0


def test_stale_uses_current_projection_flag_not_dates_or_cached_results(
    observed: ObservedCatalog,
) -> None:
    recent = projected(10, "raw.alpha", True)
    old = projected(11, "raw.beta", False)
    observed.fixture.catalog.projected = [recent, old]
    recent_time = recent.freshness.last_loaded_at
    old_time = old.freshness.last_loaded_at
    assert recent_time is not None and old_time is not None and recent_time > old_time
    marked = page(observed, {"stale": "true"})
    assert marked.total == 1 and marked.items == [recent]
    unmarked = page(observed, {"stale": "false"})
    assert unmarked.total == 1 and unmarked.items == [old]
    recent.freshness.stale = recent.upstream_deleted = False
    old.freshness.stale = old.upstream_deleted = True
    changed = page(observed, {"stale": "true"})
    assert changed.total == 1 and changed.items == [old]
    remaining = page(observed, {"stale": "false"})
    assert remaining.total == 1 and remaining.items == [recent]
    assert recent.freshness.last_loaded_at == recent_time
    assert old.freshness.last_loaded_at == old_time
    assert observed.fixture.catalog.projection_reads == len(observed.calls) == 4
