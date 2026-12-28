"""Keyword ranking through existing catalog services and normal ASGI GET handlers.

Only supplied, already-projected synthetic metadata is used. The session and
projection are fixtures, not evidence of database policy or authorization.
Unexpected metadata reads or writes fail the fixture immediately.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.api import routes as page_routes
from datafoundation.connect import catalog_read as read
from datafoundation.connect import catalog_routes as routes
from datafoundation.policy.decision import DatasetSpec, Decision, PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.principal import Principal
from tests.support.apptest import Client, make_app

NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = Principal(
    tenant_id=UUID(int=1),
    tenant_name="Synthetic",
    tenant_status="active",
    session_id=UUID(int=2),
    user_id=UUID(int=3),
    name="Owner",
    email="owner@example.test",
    identity="owner",
    roles=frozenset(),
    features=frozenset({"df.catalog.view"}),
    department=None,
    session_expires_at=datetime(2027, 1, 1, tzinfo=UTC),
)
SNAPSHOT = Snapshot(
    PolicyPrincipal(P.tenant_id, "member", "web", user_id=P.user_id, account_role="owner"),
    (),
    (),
)
ACTION_SQL = "SELECT id,key,name,description FROM df.actions ORDER BY id LIMIT 5001"


def dataset(number: int, name: str, label: str, description: str = "") -> read.DatasetRead:
    space, short_name = name.split(".")
    return read.DatasetRead(
        id=UUID(int=number),
        space=space,
        name=short_name,
        full_name=name,
        label=label,
        description=description,
        row_meaning="",
        kind="lake",
        storage="file_snapshot",
        origin="upload",
        source=None,
        primary_key=[],
        required_filters=[],
        api_only=False,
        owner=read.CatalogMember(id=P.user_id, name=P.name),
        row_estimate=None,
        large_table=False,
        freshness=read.CatalogFreshness(last_loaded_at=None, last_snapshot_id=None, stale=False),
        quality_status="unknown",
        schema_drift=None,
        upstream_deleted=False,
        my_actions=["discover"],
        created_at=NOW,
        updated_at=NOW,
    )


def action(number: int, key: str, label: str) -> Row:
    return {"id": UUID(int=number), "key": key, "name": label, "description": ""}


class MetadataTx(Tx):
    def __init__(self) -> None:
        super().__init__(None)
        self.actions: list[Row] = []
        self.action_reads = 0

    async def fetch(self, sql: str, *args: Any) -> list[Row]:
        assert sql == ACTION_SQL and not args, "unexpected metadata read"
        self.action_reads += 1
        return list(self.actions)

    async def fetchval(self, sql: str, *args: Any) -> datetime:
        assert sql == "SELECT clock_timestamp()" and not args
        return NOW

    async def execute(self, sql: str, *args: Any) -> str:
        raise AssertionError("catalog search must not write")


class MetadataDB:
    def __init__(self, tx: MetadataTx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == P.tenant_id
        yield self.tx


class ProjectedCatalog(read.CatalogRead):
    def __init__(self, tx: MetadataTx) -> None:
        super().__init__(cast(Database, MetadataDB(tx)))
        self.projected: list[read.DatasetRead] = []
        self.projection_reads = 0

    async def _datasets(
        self, tx: Tx, snapshot: Snapshot, principal: Principal, id: UUID | None = None
    ) -> list[tuple[Row, DatasetSpec, dict[str, Decision], read.DatasetRead]]:
        assert snapshot is SNAPSHOT and principal == P
        self.projection_reads += 1
        result: list[tuple[Row, DatasetSpec, dict[str, Decision], read.DatasetRead]] = []
        for item in self.projected:
            if id is not None and item.id != id:
                continue
            spec = DatasetSpec(P.tenant_id, item.id, item.space, item.name, "lake", ())
            result.append(({"id": item.id}, spec, {}, item))
        return result


@dataclass
class CatalogFixture:
    http: Client
    catalog: ProjectedCatalog
    tx: MetadataTx


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> Iterator[CatalogFixture]:
    tx = MetadataTx()
    service = ProjectedCatalog(tx)

    async def snapshot(_tx: Tx, principal: Principal, *, feature: bool) -> Snapshot:
        assert principal == P and feature
        return SNAPSHOT

    async def session(_db: Database, _token: str) -> Principal:
        return P

    def catalog_service(_db: Database) -> read.CatalogRead:
        return service

    monkeypatch.setattr(read, "_snapshot", snapshot)
    monkeypatch.setattr(page_routes, "resolve_session", session)
    monkeypatch.setattr(routes, "CatalogRead", catalog_service)
    http = Client(make_app(routers=[routes.router]))
    try:
        yield CatalogFixture(http, service, tx)
    finally:
        http.close()


def search(
    fixture: CatalogFixture, q: str, *, kinds: str = "dataset", limit: int = 20
) -> read.SearchOut:
    response = fixture.http.get(
        "/api/v1/catalog/search", params={"q": q, "kinds": kinds, "limit": limit}
    )
    assert response.status_code == 200
    return read.SearchOut.model_validate(response.json())


def test_rare_chinese_term_outranks_frequent_term(catalog: CatalogFixture) -> None:
    catalog.catalog.projected = [
        dataset(10, "raw.a", "销售汇总"),
        dataset(11, "raw.b", "销售趋势"),
        dataset(12, "raw.z", "海外地区"),
        dataset(13, "raw.c", "销售日报"),
    ]
    result = search(catalog, "海外销售")
    assert result.total == 4
    assert result.items[0].name == "raw.z"
    assert result.items[0].score > max(item.score for item in result.items[1:])
    assert all(0 < item.score <= 1 for item in result.items)
    assert catalog.catalog.projection_reads == 1 and catalog.tx.action_reads == 0


@pytest.mark.parametrize("query", ["inventory", "ＩＮＶＥＮＴＯＲＹ"])
def test_english_words_are_whole_and_fullwidth_is_normalized(
    catalog: CatalogFixture, query: str
) -> None:
    catalog.catalog.projected = [
        dataset(10, "raw.a", "Inventory"),
        dataset(11, "raw.b", "Preinventory"),
        dataset(12, "raw.c", "Inventory2"),
        dataset(13, "raw.d", "inventory stock"),
    ]
    result = search(catalog, query)
    assert [item.name for item in result.items] == ["raw.a", "raw.d"]
    assert result.total == 2


@pytest.mark.parametrize("query", ["2026", "２０２６"])
def test_numeric_words_do_not_match_longer_words(catalog: CatalogFixture, query: str) -> None:
    catalog.catalog.projected = [
        dataset(10, "raw.a", "2026"),
        dataset(11, "raw.b", "20260"),
        dataset(12, "raw.c", "x2026"),
    ]
    result = search(catalog, query)
    assert [item.name for item in result.items] == ["raw.a"]
    assert result.total == 1


def test_chinese_bigrams_allow_han_space_but_not_field_or_punctuation_join(
    catalog: CatalogFixture,
) -> None:
    catalog.catalog.projected = [
        dataset(10, "raw.a", "海", "外"),
        dataset(11, "raw.b", "海，外"),
        dataset(12, "raw.c", "海外"),
        dataset(13, "raw.d", "海 外"),
    ]
    result = search(catalog, "海外")
    assert [item.name for item in result.items] == ["raw.c", "raw.d"]
    assert result.total == 2


def test_english_words_are_not_joined_across_fields_or_punctuation(
    catalog: CatalogFixture,
) -> None:
    catalog.catalog.projected = [
        dataset(10, "raw.a", "inven", "tory"),
        dataset(11, "raw.b", "inven-tory"),
        dataset(12, "raw.c", "Inventory"),
    ]
    assert [item.name for item in search(catalog, "inventory").items] == ["raw.c"]


def test_single_chinese_character_matches_a_longer_visible_field(
    catalog: CatalogFixture,
) -> None:
    catalog.catalog.projected = [
        dataset(10, "raw.a", "海外地区"),
        dataset(11, "raw.b", "销售趋势"),
    ]
    result = search(catalog, "海")
    assert result.total == 1 and result.items[0].name == "raw.a"
    assert 0 < result.items[0].score <= 1


@pytest.mark.parametrize("query", ["", " \t ", "！？---"])
def test_legacy_empty_normalization_browses_without_invented_relevance(
    catalog: CatalogFixture, query: str
) -> None:
    catalog.catalog.projected = [
        dataset(11, "raw.b", "Inventory"),
        dataset(10, "raw.a", "销售"),
    ]
    result = search(catalog, query)
    assert [item.name for item in result.items] == ["raw.a", "raw.b"]
    assert result.total == 2 and [item.score for item in result.items] == [1, 1]


def test_unsupported_nonempty_word_does_not_turn_into_browse(
    catalog: CatalogFixture,
) -> None:
    catalog.catalog.projected = [dataset(10, "raw.a", "Inventory")]
    result = search(catalog, "Ω")
    assert result.total == 0 and result.items == []


def test_repeated_query_and_document_terms_do_not_add_weight(
    catalog: CatalogFixture,
) -> None:
    catalog.catalog.projected = [
        dataset(10, "raw.a", "inventory", "inventory inventory"),
        dataset(11, "raw.b", "inventory"),
    ]
    once = search(catalog, "inventory")
    repeated = search(catalog, "inventory INVENTORY inventory")
    assert repeated == once
    assert once.items[0].score == once.items[1].score


def test_unmatched_query_term_remains_in_normalizing_denominator(
    catalog: CatalogFixture,
) -> None:
    catalog.catalog.projected = [dataset(10, "raw.a", "inventory")]
    complete = search(catalog, "inventory")
    partial = search(catalog, "inventory absentword")
    assert complete.total == partial.total == 1
    assert 0 < partial.items[0].score < complete.items[0].score <= 1


def test_ties_use_existing_kind_name_order_not_projection_order(
    catalog: CatalogFixture,
) -> None:
    catalog.catalog.projected = [
        dataset(11, "raw.beta", "sales"),
        dataset(10, "raw.alpha", "sales"),
    ]
    catalog.tx.actions = [action(21, "beta", "sales"), action(20, "alpha", "sales")]
    first = search(catalog, "sales", kinds="dataset,action")
    catalog.catalog.projected.reverse()
    catalog.tx.actions.reverse()
    second = search(catalog, "sales", kinds="dataset,action")
    assert first == second
    assert [(item.kind, item.name) for item in first.items] == [
        ("action", "alpha"),
        ("action", "beta"),
        ("dataset", "raw.alpha"),
        ("dataset", "raw.beta"),
    ]
    assert len({item.score for item in first.items}) == 1


def test_total_is_counted_before_limit(catalog: CatalogFixture) -> None:
    catalog.catalog.projected = [
        dataset(12, "raw.c", "sales"),
        dataset(10, "raw.a", "sales"),
        dataset(11, "raw.b", "sales"),
    ]
    first = search(catalog, "sales", limit=1)
    second = search(catalog, "sales", limit=2)
    assert first.total == second.total == 3
    assert [item.name for item in first.items] == ["raw.a"]
    assert [item.name for item in second.items] == ["raw.a", "raw.b"]


def test_idf_uses_only_requested_kinds_from_current_projected_metadata(
    catalog: CatalogFixture,
) -> None:
    catalog.catalog.projected = [
        dataset(10, "raw.a", "销售"),
        dataset(11, "raw.z", "海外"),
    ]
    catalog.tx.actions = [
        action(20, "sales_a", "销售"),
        action(21, "sales_b", "销售"),
        action(22, "sales_c", "销售"),
    ]
    datasets = search(catalog, "海外销售")
    assert datasets.total == 2 and catalog.tx.action_reads == 0
    assert datasets.items[0].score == datasets.items[1].score
    combined = search(catalog, "海外销售", kinds="dataset,action")
    assert combined.total == 5 and catalog.tx.action_reads == 1
    assert combined.items[0].name == "raw.z"
    assert combined.items[0].score > max(item.score for item in combined.items[1:])
    assert catalog.catalog.projection_reads == 2


def test_search_does_not_expand_the_existing_metadata_fields(
    catalog: CatalogFixture,
) -> None:
    item = dataset(10, "raw.a", "Inventory")
    item.row_meaning = "海外"
    item.owner = read.CatalogMember(id=P.user_id, name="海外")
    catalog.catalog.projected = [item]
    result = search(catalog, "海外")
    assert result.total == 0 and result.items == []
    assert catalog.catalog.projection_reads == 1 and catalog.tx.action_reads == 0


def test_old_dataset_scoring_functions_keep_their_exact_values() -> None:
    assert read._normalize(" ＩＮＶＥＮＴＯＲＹ ") == "inventory"
    assert read._score("ＩＮＶＥＮＴＯＲＹ", "inventory") == 1
    assert read._score("orders", "raw.orders") == 0.8
    assert read._score("ordx", "orders") == 0.33333
    assert read._score("inventory", "preinventory") == 0.8
    assert read._score("z", "orders") == 0
    assert read._score("", "orders") == 1


def test_original_dataset_get_keeps_partial_match_filters_sort_and_page(
    catalog: CatalogFixture,
) -> None:
    catalog.catalog.projected = [
        dataset(12, "raw.c", "Other"),
        dataset(11, "raw.b", "Preinventory"),
        dataset(10, "raw.a", "Inventory"),
    ]
    response = catalog.http.get(
        "/api/v1/datasets",
        params={
            "q": "inventory",
            "space": "raw",
            "kind": "lake",
            "quality_status": "unknown",
            "limit": 1,
            "offset": 1,
            "sort": "full_name",
        },
    )
    assert response.status_code == 200
    result = read.DatasetList.model_validate(response.json())
    assert result.total == 2 and [item.full_name for item in result.items] == ["raw.b"]
    assert [item.name for item in search(catalog, "inventory").items] == ["raw.a"]


def test_existing_service_and_get_return_the_same_ranked_projection(
    catalog: CatalogFixture,
) -> None:
    catalog.catalog.projected = [
        dataset(10, "raw.a", "销售"),
        dataset(11, "raw.z", "海外"),
    ]
    through_service = catalog.http.run(catalog.catalog.search(P, "海外销售", ("dataset",), limit=1))
    assert search(catalog, "海外销售", limit=1) == through_service
