"""Owner filtering through the existing normal catalog GET handler.

The reused fixture supplies already-projected synthetic metadata and a normal
test session. This is not database or authorization evidence. Its transaction
rejects writes and unexpected SQL; every GET also checks that no action or
member-directory read has been added.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

import pytest

from datafoundation.connect import catalog_read as read
from tests.connect.test_catalog_keyword_ranking import NOW, CatalogFixture, dataset
from tests.connect.test_catalog_keyword_ranking import catalog as catalog

OWNER_A = UUID(int=1000)
OWNER_B = UUID(int=1001)
SAME_NAME = "Synthetic member"


def owned(
    number: int,
    full_name: str,
    owner_id: UUID,
    *,
    label: str = "Inventory",
    updated_at: datetime = NOW,
) -> read.DatasetRead:
    item = dataset(number, full_name, label)
    item.owner = read.CatalogMember(id=owner_id, name=SAME_NAME)
    item.updated_at = updated_at
    return item


def seed_two_owners(fixture: CatalogFixture) -> None:
    fixture.catalog.projected = [
        owned(200 + index, f"raw.b{index:02}", OWNER_B) for index in range(24)
    ] + [owned(100 + index, f"raw.a{index:02}", OWNER_A) for index in range(22)]


def listing(fixture: CatalogFixture, **params: str | int) -> read.DatasetList:
    before = fixture.catalog.projection_reads
    response = fixture.http.get("/api/v1/datasets", params=params)
    assert response.status_code == 200
    result = read.DatasetList.model_validate(response.json())
    assert fixture.catalog.projection_reads == before + 1
    assert fixture.tx.action_reads == 0
    return result


def test_owner_total_is_filtered_before_two_pages(catalog: CatalogFixture) -> None:
    seed_two_owners(catalog)

    first = listing(catalog, owner_id=str(OWNER_A), limit=20, offset=0)
    second = listing(catalog, owner_id=str(OWNER_A), limit=20, offset=20)

    assert first.total == second.total == 22
    assert [item.full_name for item in first.items] == [f"raw.a{index:02}" for index in range(20)]
    assert [item.full_name for item in second.items] == ["raw.a20", "raw.a21"]
    assert all(item.owner.id == OWNER_A for item in first.items + second.items)
    assert len({item.id for item in first.items + second.items}) == 22


@pytest.mark.parametrize(
    ("owner_id", "prefix", "total"),
    [(OWNER_A, "a", 22), (OWNER_B, "b", 24)],
    ids=["owner-a", "owner-b"],
)
def test_owner_uuid_disambiguates_identical_returned_names(
    catalog: CatalogFixture, owner_id: UUID, prefix: str, total: int
) -> None:
    seed_two_owners(catalog)
    assert {item.owner.name for item in catalog.catalog.projected} == {SAME_NAME}
    assert {item.owner.id for item in catalog.catalog.projected} == {OWNER_A, OWNER_B}

    result = listing(catalog, owner_id=str(owner_id), limit=50)

    assert result.total == total
    assert [item.full_name for item in result.items] == [
        f"raw.{prefix}{index:02}" for index in range(total)
    ]
    assert all(item.owner.id == owner_id and item.owner.name == SAME_NAME for item in result.items)


def test_owner_combines_with_original_query_space_kind_and_quality(
    catalog: CatalogFixture,
) -> None:
    warning = owned(15, "raw.warning", OWNER_A)
    warning.quality_status = "warn"
    api = owned(16, "raw.endpoint", OWNER_A)
    api.kind = "api"
    api.storage = None
    api.api_only = True
    catalog.catalog.projected = [
        owned(14, "raw.other_owner", OWNER_B),
        owned(13, "other.inventory", OWNER_A),
        owned(12, "raw.c", OWNER_A, label="Other"),
        owned(11, "raw.b", OWNER_A, label="Preinventory"),
        owned(10, "raw.a", OWNER_A),
        warning,
        api,
    ]

    result = listing(
        catalog,
        owner_id=str(OWNER_A),
        q="inventory",
        space="raw",
        kind="lake",
        quality_status="unknown",
        sort="full_name",
        limit=1,
        offset=1,
    )

    assert result.total == 2
    assert [item.full_name for item in result.items] == ["raw.b"]
    assert result.items[0].owner.id == OWNER_A


@pytest.mark.parametrize(
    ("sort", "first_names", "second_names"),
    [
        ("full_name", ["raw.alpha", "raw.bravo"], ["raw.charlie", "raw.delta"]),
        ("-updated_at", ["raw.bravo", "raw.charlie"], ["raw.delta", "raw.alpha"]),
    ],
    ids=["full-name", "updated-at"],
)
def test_owner_sort_and_page_preserve_the_existing_stable_order(
    catalog: CatalogFixture, sort: str, first_names: list[str], second_names: list[str]
) -> None:
    recent = NOW + timedelta(seconds=10)
    catalog.catalog.projected = [
        owned(13, "raw.delta", OWNER_A, updated_at=NOW + timedelta(seconds=5)),
        owned(12, "raw.charlie", OWNER_A, updated_at=recent),
        owned(20, "raw.newest_other", OWNER_B, updated_at=NOW + timedelta(seconds=20)),
        owned(11, "raw.bravo", OWNER_A, updated_at=recent),
        owned(10, "raw.alpha", OWNER_A),
    ]

    first = listing(
        catalog,
        owner_id=str(OWNER_A),
        q="inventory",
        space="raw",
        sort=sort,
        limit=2,
        offset=0,
    )
    second = listing(
        catalog,
        owner_id=str(OWNER_A),
        q="inventory",
        space="raw",
        sort=sort,
        limit=2,
        offset=2,
    )

    assert first.total == second.total == 4
    assert [item.full_name for item in first.items] == first_names
    assert [item.full_name for item in second.items] == second_names
    assert all(item.owner.id == OWNER_A for item in first.items + second.items)
    assert len({item.id for item in first.items + second.items}) == 4


def test_absent_owner_keeps_the_original_total_and_last_page(catalog: CatalogFixture) -> None:
    seed_two_owners(catalog)

    first = listing(catalog, limit=20, offset=0)
    last = listing(catalog, limit=20, offset=40)

    assert first.total == last.total == 46
    assert [item.full_name for item in first.items] == [f"raw.a{index:02}" for index in range(20)]
    assert [item.full_name for item in last.items] == [
        f"raw.b{index:02}" for index in range(18, 24)
    ]
    assert all(item.owner.id == OWNER_A for item in first.items)
    assert all(item.owner.id == OWNER_B for item in last.items)


def test_valid_owner_without_projected_rows_is_a_normal_empty_list(
    catalog: CatalogFixture,
) -> None:
    seed_two_owners(catalog)

    result = listing(catalog, owner_id=str(UUID(int=1002)), limit=20, offset=0)

    assert result.total == 0
    assert result.items == []
