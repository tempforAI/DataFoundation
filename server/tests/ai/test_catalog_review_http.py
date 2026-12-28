"""Normal catalog-review HTTP contracts over in-memory ordinary text suggestions.

The original registered handlers, login guard, and matching CSRF cookie/header
run through ASGI. Only the session resolver and CatalogService are fixtures.
This is not evidence of database writes, policy decisions, or model execution.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID

import httpx
import pytest

from datafoundation.ai import catalog_routes as routes
from datafoundation.ai.catalog_service import CatalogService
from datafoundation.ai.errors import AiError
from datafoundation.api import routes as page_routes
from datafoundation.api.routes import CookieNames
from datafoundation.connect.repository import SourceConflict
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal
from tests.support.apptest import Client, make_app

DATASET, OTHER_DATASET = UUID(int=100), UUID(int=200)
FIRST, SECOND, THIRD, OTHER = (UUID(int=value) for value in (10, 11, 12, 20))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
SESSION, CSRF = "synthetic-review-session", "synthetic-review-csrf"
P = Principal(
    tenant_id=UUID(int=1),
    tenant_name="Synthetic",
    tenant_status="active",
    session_id=UUID(int=2),
    user_id=UUID(int=3),
    name="Reviewer",
    email="reviewer@example.test",
    identity="member",
    roles=frozenset({"member"}),
    features=frozenset({"df.dataset.manage"}),
    department=None,
    session_expires_at=datetime(2027, 1, 1, tzinfo=UTC),
)


def _suggestion(
    id: UUID,
    field: Literal["label", "description", "row_meaning"],
    old: str,
    suggested: str,
    *,
    dataset: UUID = DATASET,
) -> dict[str, Any]:
    return {
        "id": id,
        "dataset": {
            "id": dataset,
            "name": "raw.devices" if dataset == DATASET else "raw.other",
        },
        "column_name": None,
        "field": field,
        "suggested_value": suggested,
        "current_value": old,
        "source": "rule",
        "confidence": None,
        "evidence": "Synthetic ordinary metadata suggestion",
        "status": "pending",
        "created_at": NOW,
    }


class MemoryCatalog:
    """Supplied already-reviewable rows; never opens a database or a model."""

    def __init__(self) -> None:
        self.rows = {
            FIRST: _suggestion(FIRST, "label", "旧设备名", "设备"),
            SECOND: _suggestion(SECOND, "description", "旧说明", "设备档案说明"),
            THIRD: _suggestion(THIRD, "row_meaning", "旧行含义", "每行代表一台设备"),
            OTHER: _suggestion(OTHER, "label", "其他旧名", "其他表", dataset=OTHER_DATASET),
        }
        self.metadata = {
            (DATASET, "label"): "旧设备名",
            (DATASET, "description"): "旧说明",
            (DATASET, "row_meaning"): "旧行含义",
            (OTHER_DATASET, "label"): "其他旧名",
        }
        self.list_calls: list[tuple[UUID | None, str, int, int]] = []
        self.decisions: list[tuple[UUID, bool, Any]] = []
        self.fail_once: dict[UUID, AiError | SourceConflict] = {}

    async def list(
        self, principal: Principal, dataset: UUID | None, status: str, limit: int, offset: int
    ) -> tuple[list[dict[str, Any]], int]:
        assert principal == P
        self.list_calls.append((dataset, status, limit, offset))
        items = [
            dict(row)
            for row in self.rows.values()
            if (dataset is None or row["dataset"]["id"] == dataset) and row["status"] == status
        ]
        return items[offset : offset + limit], len(items)

    async def decide_suggestion(
        self, principal: Principal, id: UUID, *, accept: bool, value: Any = None
    ) -> dict[str, Any]:
        assert principal == P
        row = self.rows[id]
        assert row["status"] == "pending", "settled suggestions must not be resubmitted"
        self.decisions.append((id, accept, value))
        error = self.fail_once.pop(id, None)
        if error is not None:
            raise error
        if accept:
            chosen = row["suggested_value"] if value is None else value
            assert isinstance(chosen, str)
            self.metadata[(row["dataset"]["id"], row["field"])] = chosen
        row["status"] = "accepted" if accept else "rejected"
        return dict(row)


@dataclass
class ReviewFixture:
    http: Client
    service: MemoryCatalog
    cookies: dict[str, str]

    def get(
        self,
        *,
        dataset: UUID = DATASET,
        status: str = "pending",
        limit: int = 50,
        offset: int = 0,
    ) -> httpx.Response:
        return self.http.get(
            "/api/v1/catalog/suggestions",
            cookies=self.cookies,
            params={
                "dataset_id": str(dataset),
                "status": status,
                "limit": limit,
                "offset": offset,
            },
        )

    def post(self, suffix: str, body: dict[str, Any] | None = None) -> httpx.Response:
        kwargs: dict[str, Any] = {
            "cookies": self.cookies,
            "headers": {"X-CSRF-Token": CSRF},
        }
        if body is not None:
            kwargs["json"] = body
        return self.http.post(f"/api/v1/catalog/suggestions{suffix}", **kwargs)


@pytest.fixture
def review(monkeypatch: pytest.MonkeyPatch) -> Iterator[ReviewFixture]:
    app = make_app(routers=[routes.router])
    memory = MemoryCatalog()
    database = app.state.db
    names = cast(CookieNames, app.state.cookie_names)

    async def session(db: Database, token: str) -> Principal:
        assert db is database and token == SESSION
        return P

    def service(db: Database) -> CatalogService:
        assert db is database
        return cast(CatalogService, memory)

    monkeypatch.setattr(page_routes, "resolve_session", session)
    monkeypatch.setattr(routes, "CatalogService", service)
    http = Client(app)
    try:
        yield ReviewFixture(http, memory, {names.session: SESSION, names.csrf: CSRF})
    finally:
        http.close()


def test_dataset_pending_get_preserves_scope_total_and_page(review: ReviewFixture) -> None:
    response = review.get(limit=2, offset=1)
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 3
    assert [item["id"] for item in payload["items"]] == [str(SECOND), str(THIRD)]
    assert all(item["dataset"]["id"] == str(DATASET) for item in payload["items"])
    assert [item["field"] for item in payload["items"]] == ["description", "row_meaning"]
    assert review.service.list_calls == [(DATASET, "pending", 2, 1)]
    assert review.service.decisions == []


def test_single_accept_passes_explicit_text_value_through_http(review: ReviewFixture) -> None:
    value = "本团队设备档案"
    response = review.post(f"/{FIRST}/accept", {"value": value})
    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == str(FIRST) and payload["status"] == "accepted"
    assert payload["field"] == "label" and payload["dataset"]["id"] == str(DATASET)
    assert payload["suggested_value"] == "设备" and payload["current_value"] == "旧设备名"
    assert review.service.decisions == [(FIRST, True, value)]
    assert review.service.metadata[(DATASET, "label")] == value
    pending = review.get()
    assert pending.status_code == 200 and pending.json()["total"] == 2
    assert [item["id"] for item in pending.json()["items"]] == [str(SECOND), str(THIRD)]


def test_single_reject_changes_only_the_suggestion_state(review: ReviewFixture) -> None:
    before = dict(review.service.metadata)
    response = review.post(f"/{SECOND}/reject")
    assert response.status_code == 200
    assert response.json()["id"] == str(SECOND)
    assert response.json()["status"] == "rejected"
    assert review.service.decisions == [(SECOND, False, None)]
    assert review.service.metadata == before
    pending = review.get()
    assert pending.status_code == 200
    assert [item["id"] for item in pending.json()["items"]] == [str(FIRST), str(THIRD)]


@pytest.mark.parametrize(
    "failure",
    [AiError("validation_failed"), SourceConflict("version_conflict")],
    ids=["ordinary-text-error", "ordinary-version-conflict"],
)
def test_batch_http_200_keeps_partial_results_and_manual_pending_retry(
    review: ReviewFixture, failure: AiError | SourceConflict
) -> None:
    review.service.fail_once[THIRD] = failure
    response = review.post(
        "/decide",
        {"decisions": [{"id": str(id), "op": "accept"} for id in (FIRST, SECOND, THIRD)]},
    )
    assert response.status_code == 200
    assert response.json() == {
        "applied": [str(FIRST), str(SECOND)],
        "failed": [{"id": str(THIRD), "code": str(failure)}],
    }
    assert review.service.decisions == [
        (FIRST, True, None),
        (SECOND, True, None),
        (THIRD, True, None),
    ]
    assert review.service.metadata[(DATASET, "label")] == "设备"
    assert review.service.metadata[(DATASET, "description")] == "设备档案说明"
    assert review.service.metadata[(DATASET, "row_meaning")] == "旧行含义"
    remaining = review.get()
    assert remaining.status_code == 200 and remaining.json()["total"] == 1
    assert [item["id"] for item in remaining.json()["items"]] == [str(THIRD)]
    assert remaining.json()["items"][0]["status"] == "pending"
    assert len(review.service.decisions) == 3

    # A separate explicit request follows the refreshed pending item, not a retry loop.
    retry = review.post("/decide", {"decisions": [{"id": str(THIRD), "op": "accept"}]})
    assert retry.status_code == 200
    assert retry.json() == {"applied": [str(THIRD)], "failed": []}
    assert review.service.decisions == [
        (FIRST, True, None),
        (SECOND, True, None),
        (THIRD, True, None),
        (THIRD, True, None),
    ]
    assert review.service.metadata[(DATASET, "row_meaning")] == "每行代表一台设备"
    empty = review.get()
    assert empty.status_code == 200 and empty.json() == {"items": [], "total": 0}
    accepted = review.get(status="accepted")
    assert accepted.status_code == 200
    assert [item["id"] for item in accepted.json()["items"]] == [
        str(FIRST),
        str(SECOND),
        str(THIRD),
    ]


def test_batch_preserves_explicit_value_and_per_item_operation(review: ReviewFixture) -> None:
    value = "团队设备名称"
    before_description = review.service.metadata[(DATASET, "description")]
    response = review.post(
        "/decide",
        {
            "decisions": [
                {"id": str(FIRST), "op": "accept", "value": value},
                {"id": str(SECOND), "op": "reject"},
            ]
        },
    )
    assert response.status_code == 200
    assert response.json() == {"applied": [str(FIRST), str(SECOND)], "failed": []}
    assert review.service.decisions == [(FIRST, True, value), (SECOND, False, None)]
    assert review.service.metadata[(DATASET, "label")] == value
    assert review.service.metadata[(DATASET, "description")] == before_description
    assert review.service.rows[FIRST]["status"] == "accepted"
    assert review.service.rows[SECOND]["status"] == "rejected"
