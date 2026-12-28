"""Stored-connectivity list filtering over supplied visible synthetic sources.

The actual GET handlers and existing list/summary methods run through ASGI.
Only the session and already-visible source set are supplied by this unit fixture;
this is not a database, policy, or external-connectivity test.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

import pytest

from datafoundation.api import routes as page_routes
from datafoundation.config import Role, load_settings
from datafoundation.connect import source_routes as routes
from datafoundation.connect.source_projection import Connectivity, Discovery, Member, SourceOut
from datafoundation.connect.source_routes import SourceCatalog
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal
from tests.support.apptest import Client, NoDatabase, make_app
from tests.support.env import base_env

NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = Principal(
    tenant_id=UUID(int=1),
    tenant_name="Synthetic",
    tenant_status="active",
    session_id=UUID(int=2),
    user_id=UUID(int=3),
    name="Member",
    email="member@example.test",
    identity="member",
    roles=frozenset(),
    features=frozenset(),
    department=None,
    session_expires_at=datetime(2027, 1, 1, tzinfo=UTC),
)


def _source(
    number: int,
    name: str,
    status: Literal["unknown", "ok", "failed"],
    *,
    kind: str = "file",
    lifecycle: Literal["draft", "enabled", "disabled"] = "enabled",
    needs_retest: bool = False,
) -> SourceOut:
    return SourceOut(
        id=UUID(int=number),
        key=f"fixture_{number}",
        name=name,
        type=kind,
        description="Stored synthetic source metadata",
        config={},
        my_actions=["discover"],
        credentials={},
        allow_actions=False,
        max_concurrency=2,
        query_timeout_seconds=30,
        lifecycle=lifecycle,
        connectivity=Connectivity(
            status=status,
            category="timeout" if status == "failed" else status,
            checked_at=None if status == "unknown" else NOW,
            config_version_tested=None if status == "unknown" else 1,
            needs_retest=needs_retest or status == "unknown",
        ),
        discovery=Discovery(
            status="never",
            discovered_at=None,
            last_seq=None,
            truncated=False,
        ),
        config_version=2 if needs_retest else 1,
        owner=Member(id=P.user_id, name=P.name),
        created_at=NOW,
        updated_at=NOW,
        network={"mode": "direct"},
    )


class VisibleCatalog(SourceCatalog):
    def __init__(self) -> None:
        super().__init__(cast(Database, NoDatabase()), load_settings(base_env(), Role.SERVER))
        self.visible = [
            _source(10, "Alpha Failed", "failed"),
            _source(11, "Beta History", "failed", needs_retest=True),
            _source(12, "Gamma Failed", "failed", kind="http_api", lifecycle="disabled"),
            _source(13, "Delta Ready", "ok"),
            _source(14, "Epsilon Ready", "ok", kind="http_api"),
            _source(15, "Zeta New", "unknown", lifecycle="draft"),
            _source(16, "Eta New", "unknown"),
        ]

    async def _visible(
        self, principal: Principal, id: UUID | None = None, *, created: bool = False
    ) -> list[SourceOut]:
        assert principal == P
        return [source for source in self.visible if id is None or source.id == id]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Client, VisibleCatalog]]:
    catalog = VisibleCatalog()

    async def session(_db: Database, _token: str) -> Principal:
        return P

    monkeypatch.setattr(page_routes, "resolve_session", session)
    monkeypatch.setattr(routes, "_service", lambda _request: catalog)
    http = Client(make_app(routers=[routes.router]))
    try:
        yield http, catalog
    finally:
        http.close()


def test_omitted_filter_preserves_original_response(client: tuple[Client, VisibleCatalog]) -> None:
    http, catalog = client
    response = http.get("/api/v1/sources")
    assert response.status_code == 200
    assert response.json() == http.run(catalog.list(P)).model_dump(mode="json")
    assert response.json()["total"] == 7
    assert [source["name"] for source in response.json()["items"]] == [
        "Alpha Failed",
        "Beta History",
        "Delta Ready",
        "Epsilon Ready",
        "Eta New",
        "Gamma Failed",
        "Zeta New",
    ]
    old_query = http.get("/api/v1/sources?type=file&lifecycle=enabled&q=history")
    assert old_query.status_code == 200
    assert old_query.json()["total"] == 1
    assert old_query.json()["items"][0]["id"] == str(UUID(int=11))


def test_failed_pages_match_summary_and_include_historical_failure(
    client: tuple[Client, VisibleCatalog],
) -> None:
    http, _catalog = client
    summary = http.get("/api/v1/sources/summary")
    first = http.get("/api/v1/sources?connectivity=failed&limit=2&offset=0")
    second = http.get("/api/v1/sources?connectivity=failed&limit=2&offset=2")
    assert summary.status_code == first.status_code == second.status_code == 200
    assert summary.json()["connectivity_failed"] == 3
    assert first.json()["total"] == second.json()["total"] == 3
    items = first.json()["items"] + second.json()["items"]
    assert [source["id"] for source in items] == [str(UUID(int=n)) for n in (10, 11, 12)]
    assert items[1]["connectivity"]["status"] == "failed"
    assert items[1]["connectivity"]["needs_retest"] is True
    assert items[1]["connectivity"]["config_version_tested"] == 1
    assert items[1]["config_version"] == 2


@pytest.mark.parametrize(
    ("status", "numbers"),
    [("unknown", (16, 15)), ("ok", (13, 14)), ("failed", (10, 11, 12))],
)
def test_each_stored_status_filters_before_pagination(
    client: tuple[Client, VisibleCatalog], status: str, numbers: tuple[int, ...]
) -> None:
    http, _catalog = client
    response = http.get(f"/api/v1/sources?connectivity={status}&limit=1&offset=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == len(numbers)
    assert [source["id"] for source in payload["items"]] == [str(UUID(int=numbers[1]))]
    assert payload["items"][0]["connectivity"]["status"] == status


def test_connectivity_composes_with_original_filters_and_sort(
    client: tuple[Client, VisibleCatalog],
) -> None:
    http, _catalog = client
    response = http.get(
        "/api/v1/sources?connectivity=failed&type=file&lifecycle=enabled"
        "&q=history&sort=-updated_at&limit=1&offset=0"
    )
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert [source["id"] for source in response.json()["items"]] == [str(UUID(int=11))]


def test_connectivity_is_an_optional_typed_query_parameter() -> None:
    schema = make_app(routers=[routes.router]).openapi()
    parameters = schema["paths"]["/api/v1/sources"]["get"]["parameters"]
    parameter = next(item for item in parameters if item["name"] == "connectivity")
    assert parameter["in"] == "query"
    assert parameter["required"] is False
    assert parameter["schema"]["anyOf"] == [
        {"enum": ["unknown", "ok", "failed"], "type": "string"},
        {"type": "null"},
    ]
