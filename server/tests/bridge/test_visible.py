"""Visibility is delegated to the authoritative main program without policy reimplementation."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import httpx
import pytest

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.visible import VisibleError, check_visible, list_visible

pytestmark = pytest.mark.security


@pytest.mark.asyncio
async def test_visible_check_keeps_order_and_role_separation() -> None:
    ids = [uuid4(), uuid4()]
    member = uuid4()
    sent = []
    response = {"mode": "check", "authz_version": 3, "visible": [str(ids[1])]}

    def respond(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=response)

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(respond))
    try:
        assert await check_visible(client, "token", "orders", ids, service=True, user=member) == (
            3,
            (ids[1],),
        )
        assert sent[-1]["user_id"] == str(member)
        assert await check_visible(client, "token", "orders", ids) == (3, (ids[1],))
        assert "user_id" not in sent[-1]
        for kwargs in ({"service": True}, {"user": member}):
            with pytest.raises(VisibleError):
                await check_visible(client, "token", "orders", ids, **kwargs)
        response["visible"] = [str(uuid4())]
        with pytest.raises(VisibleError):
            await check_visible(client, "token", "orders", ids)
        with pytest.raises(VisibleError):
            await check_visible(client, "token", "orders", ids + ids)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_visibility_list_restart_on_version_and_unrestricted() -> None:
    a = str(uuid4())
    b = str(uuid4())

    def page(version: int, items: list[Any], cursor: str | None) -> dict[str, Any]:
        return {
            "mode": "list",
            "object": "orders",
            "match": "record_id",
            "authz_version": version,
            "hidden_properties": ["salary"],
            "unrestricted": False,
            "items": items,
            "next_cursor": cursor,
        }

    responses = [
        page(2, [a], "next"),
        page(3, [b], None),
        page(3, [a], "new"),
        page(3, [b], None),
        page(4, [], None) | {"unrestricted": True},
    ]
    query: list[dict[str, Any]] = []

    def respond(req: httpx.Request) -> httpx.Response:
        query.append(json.loads(req.content))
        return httpx.Response(200, json=responses.pop(0))

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(respond))
    try:
        found = await list_visible(client, "token", "orders")
        assert (
            found.values == (a, b)
            and found.authz_version == 3
            and found.hidden_properties == ("salary",)
        )
        assert "cursor" not in query[0] and query[1]["cursor"] == "next"
        assert "cursor" not in query[2] and query[3]["cursor"] == "new"
        assert (await list_visible(client, "token", "orders")).unrestricted
        assert not responses
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "mutate",
    [
        {"unrestricted": True, "items": [["secret"]]},
        {"items": [[""]]},
        {"items": [["x"], ["x"]]},
        {"next_cursor": "again", "items": []},
        {"authz_version": -1},
        {"match": "record_id"},
        {"hidden_properties": ["x", "x"]},
    ],
)
@pytest.mark.asyncio
async def test_reject_malformed_identity_pages(mutate: dict[str, Any]) -> None:
    page = {
        "mode": "list",
        "object": "orders",
        "match": "identity",
        "authz_version": 1,
        "unrestricted": False,
        "hidden_properties": [],
        "items": [["x", "y"]],
        "next_cursor": None,
    }
    client = ZensClient(
        "https://zens.test",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=page | mutate)),
    )
    try:
        with pytest.raises(VisibleError):
            await list_visible(client, "token", "orders", match="identity")
    finally:
        await client.aclose()
