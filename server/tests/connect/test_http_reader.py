from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from typing import Any

import httpx
import pytest

from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.http import reader
from datafoundation.connect.http.reader import Reader
from datafoundation.connect.http.spec import SpecFailure, render, validate_spec
from datafoundation.connect.http.transport import HttpFailure, JsonResponse


def spec(auth: dict[str, Any], **endpoint: Any) -> dict[str, Any]:
    return {
        "spec_version": 1,
        "base_url": "https://fixture.test",
        "auth": auth,
        "rate_limit": {"requests_per_second": 50, "burst": 50},
        "read_endpoints": [
            {
                "key": "items",
                "name": "Items",
                "method": "GET",
                "path": "/items",
                "realtime": {"enabled": True, "max_pages": 3},
                **endpoint,
            }
        ],
    }


@pytest.mark.req("06:C-19")
@pytest.mark.req("06:C-26")
def test_static_spec_pointers_and_missing_template() -> None:
    original = spec(
        {"type": "none"},
        params={
            "type": "object",
            "additionalProperties": False,
            "properties": {"x": {"type": "string"}},
        },
    )
    validate_spec(original)
    invalid: list[tuple[str, Callable[[dict[str, Any]], Any]]] = [
        ("/base_url", lambda v: v.pop("base_url")),
        ("/read_endpoints/0/path", lambda v: v["read_endpoints"][0].update(path="not-a-path")),
        (
            "/read_endpoints/0/records_path",
            lambda v: v["read_endpoints"][0].update(records_path="$[*]"),
        ),
        (
            "/default_headers/Authorization",
            lambda v: v.update(default_headers={"Authorization": "x"}),
        ),
        (
            "/read_endpoints/0/query/x",
            lambda v: v["read_endpoints"][0].update(query={"x": "{{params.y}}"}),
        ),
    ]
    for pointer, action in invalid:
        value = deepcopy(original)
        action(value)
        with pytest.raises(SpecFailure) as error:
            validate_spec(value)
        assert error.value.pointer == pointer
    assert render({"x": "{{params.x}}", "n": 2}, {}, mode="query") == {"n": 2}
    assert render({"x": "{{params.x}}"}, {"x": 2}) == {"x": 2}
    with pytest.raises(SpecFailure):
        render("/{{params.x}}", {}, mode="path")


@pytest.mark.req("06:C-20")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth,headers,query",
    [
        ({"type": "none"}, {}, {}),
        (
            {"type": "api_key", "in": "header", "name": "X-Key", "secret": "token"},
            {"X-Key": "sample"},
            {},
        ),
        (
            {"type": "api_key", "in": "query", "name": "key", "secret": "token"},
            {},
            {"key": "sample"},
        ),
        ({"type": "bearer", "secret": "token"}, {"Authorization": "Bearer sample"}, {}),
        (
            {"type": "basic", "username": "user", "secret": "token"},
            {"Authorization": "Basic dXNlcjpzYW1wbGU="},
            {},
        ),
    ],
)
async def test_auth_injection(
    monkeypatch: pytest.MonkeyPatch,
    auth: dict[str, Any],
    headers: dict[str, str],
    query: dict[str, str],
) -> None:
    async def response(policy: EgressPolicy, method: str, url: str, **kwargs: Any) -> JsonResponse:
        assert kwargs["headers"] == headers
        assert dict(httpx.URL(url).params) == query
        return JsonResponse(200, [{"id": 1}], (), None)

    monkeypatch.setattr(reader, "request_json", response)
    r = Reader(spec(auth), {"token": Secret("sample")}, EgressPolicy("single"))
    assert (await r.read("items", {})).records == ({"id": 1},)


@pytest.mark.req("06:C-20")
@pytest.mark.asyncio
async def test_oauth_cache_and_refresh_once(monkeypatch: pytest.MonkeyPatch) -> None:
    tokens, requests = 0, 0
    auth = {
        "type": "oauth2_client_credentials",
        "token_url": "https://auth.test/token",
        "client_id": "client",
        "secret": "token",
    }

    async def response(policy: EgressPolicy, method: str, url: str, **kwargs: Any) -> JsonResponse:
        nonlocal tokens, requests
        if "auth.test" in url:
            tokens += 1
            assert kwargs["form"] == {
                "grant_type": "client_credentials",
                "client_id": "client",
                "client_secret": "sample",
            }
            assert kwargs["limits"].redirects == 0
            return JsonResponse(
                200, {"access_token": f"token{tokens}", "expires_in": 3600}, (), None
            )
        requests += 1
        assert kwargs["headers"]["Authorization"] == f"Bearer token{tokens}"
        return JsonResponse(401 if requests == 2 else 200, [{"id": 1}], (), None)

    monkeypatch.setattr(reader, "request_json", response)
    r = Reader(spec(auth), {"token": Secret("sample")}, EgressPolicy("single"))
    for _ in range(3):
        assert (await r.read("items", {})).records == ({"id": 1},)
    assert (tokens, requests) == (2, 4)


@pytest.mark.req("06:C-21")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pagination",
    [
        {"type": "none"},
        {
            "type": "offset",
            "offset_param": "offset",
            "limit_param": "limit",
            "limit": 1,
            "total_path": "$.total",
        },
        {"type": "page", "page_param": "page", "size": 1, "total_pages_path": "$.total"},
        {"type": "cursor", "cursor_param": "cursor", "cursor_path": "$.cursor"},
        {"type": "next_url", "next_url_path": "$.next"},
        {"type": "link_header", "rel": "next"},
    ],
)
async def test_pagination(monkeypatch: pytest.MonkeyPatch, pagination: dict[str, Any]) -> None:
    calls = 0

    async def response(policy: EgressPolicy, method: str, url: str, **kwargs: Any) -> JsonResponse:
        nonlocal calls
        args = dict(httpx.URL(url).params)
        calls += 1
        kind = pagination["type"]
        if kind == "offset":
            assert args["offset"] == str(calls - 1)
        if kind == "page":
            assert args["page"] == str(calls)
        if kind == "cursor" and calls > 1:
            assert args["cursor"] == "next"
        if kind in ("next_url", "link_header") and calls > 1:
            assert args["page"] == "2"
        body = {
            "records": [{"id": calls}],
            "total": 2,
            "cursor": "next" if calls == 1 else None,
            "next": "https://fixture.test/items?page=2" if calls == 1 else None,
        }
        links = ('<https://fixture.test/items?page=2>; rel="next"',) if calls == 1 else ()
        return JsonResponse(200, body, links, None)

    monkeypatch.setattr(reader, "request_json", response)
    r = Reader(
        spec({"type": "none"}, records_path="$.records", pagination=pagination),
        {},
        EgressPolicy("single"),
    )
    result = await r.read("items", {})
    expected = 1 if pagination["type"] == "none" else 2
    assert calls == result.pages == expected
    assert len(result.records) == expected


@pytest.mark.req("06:C-21")
@pytest.mark.req("06:C-22")
@pytest.mark.asyncio
async def test_bad_next_url_cursor_and_business_result(monkeypatch: pytest.MonkeyPatch) -> None:
    data: dict[str, Any] = {
        "records": [{"id": 1}],
        "next": "https://wrong.test/",
        "cursor": "repeat",
        "code": 1,
    }

    async def response(policy: EgressPolicy, method: str, url: str, **kwargs: Any) -> JsonResponse:
        return JsonResponse(200, data, (), None)

    monkeypatch.setattr(reader, "request_json", response)
    for pagination, check, expected in [
        ({"type": "next_url", "next_url_path": "$.next"}, {}, "protocol_error"),
        (
            {"type": "cursor", "cursor_param": "cursor", "cursor_path": "$.cursor"},
            {},
            "pagination_loop",
        ),
        ({"type": "none"}, {"error_check": {"path": "$.code", "ok_values": [0]}}, "upstream_error"),
    ]:
        r = Reader(
            spec({"type": "none"}, records_path="$.records", pagination=pagination, **check),
            {},
            EgressPolicy("single"),
        )
        with pytest.raises(HttpFailure, match=expected):
            await r.read("items", {})


@pytest.mark.req("06:C-23")
@pytest.mark.asyncio
async def test_retry_after_status_and_network(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    sleeps: list[float] = []

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    async def response(policy: EgressPolicy, method: str, url: str, **kwargs: Any) -> JsonResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise HttpFailure("connect_failed")
        if calls == 2:
            return JsonResponse(429, None, (), "2")
        return JsonResponse(200, [{"id": 1}], (), None)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(reader, "request_json", response)
    r = Reader(spec({"type": "none"}), {}, EgressPolicy("single"))
    assert (await r.read("items", {})).records == ({"id": 1},)
    assert sleeps == [1, 2]


@pytest.mark.req("06:C-20")
@pytest.mark.asyncio
@pytest.mark.parametrize("format", ["query", "json"])
async def test_oauth_custom_exchange_inject_query(
    monkeypatch: pytest.MonkeyPatch, format: str
) -> None:
    auth = {
        "type": "oauth2_client_credentials",
        "token_url": "https://auth.test/token",
        "client_id": "client",
        "client_auth": "basic",
        "secret": "token",
        "scope": "read",
        "audience": "sample",
        "inject": {"in": "query", "name": "access", "prefix": ""},
        "request": {
            "method": "POST",
            "format": format,
            "grant_type": None,
            "extra_params": {"extra": "x"},
        },
        "response": {"access_token_path": "$.data.token", "default_ttl_seconds": 3600},
    }

    async def response(policy: EgressPolicy, method: str, url: str, **kwargs: Any) -> JsonResponse:
        args = dict(httpx.URL(url).params)
        if "auth.test" in url:
            assert kwargs["headers"]["Authorization"] == "Basic Y2xpZW50OnNhbXBsZQ=="
            assert (args if format == "query" else kwargs["body"]) == {
                "extra": "x",
                "scope": "read",
                "audience": "sample",
            }
            return JsonResponse(200, {"data": {"token": "synthetic"}}, (), None)
        assert args["access"] == "synthetic"
        return JsonResponse(200, [{"id": 1}], (), None)

    monkeypatch.setattr(reader, "request_json", response)
    r = Reader(spec(auth), {"token": Secret("sample")}, EgressPolicy("single"))
    assert (await r.read("items", {})).records == ({"id": 1},)


@pytest.mark.req("06:C-25")
@pytest.mark.asyncio
async def test_nonlive_read_validation_and_status(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Reader(spec({"type": "none"}, realtime={"enabled": False}), {}, EgressPolicy("single"))
    with pytest.raises(HttpFailure, match="api_dataset_not_queryable"):
        await r.read("items", {})
    with pytest.raises(HttpFailure, match="protocol_error"):
        await r.read("missing", {})
    with pytest.raises(ValueError):
        Reader(spec({"type": "none"}), {}, EgressPolicy("single"), concurrency=0)
    for params in (
        {"type": "object", "additionalProperties": True},
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {"x": {"type": "string", "pattern": "x"}},
        },
    ):
        with pytest.raises(SpecFailure):
            Reader(spec({"type": "none"}, params=params), {}, EgressPolicy("single"))
    r = Reader(
        spec(
            {"type": "none"},
            params={
                "type": "object",
                "additionalProperties": False,
                "required": ["x"],
                "properties": {"x": {"type": "array", "items": {"type": "integer"}}},
            },
        ),
        {},
        EgressPolicy("single"),
    )
    with pytest.raises(SpecFailure, match="api_params_invalid"):
        await r.read("items", {})
    with pytest.raises(ValueError):
        await r.read("items", {"x": [1]}, max_rows=0)
    for status, category in (
        (401, "auth_failed"),
        (403, "permission_denied"),
        (404, "database_not_found"),
        (418, "upstream_error"),
    ):

        async def response(*args: Any, status: int = status, **kwargs: Any) -> JsonResponse:
            return JsonResponse(status, None, (), None)

        monkeypatch.setattr(reader, "request_json", response)
        with pytest.raises(HttpFailure, match=category):
            await r.read("items", {"x": [1]})

    async def malformed(*args: Any, **kwargs: Any) -> JsonResponse:
        return JsonResponse(200, {}, (), None)

    monkeypatch.setattr(reader, "request_json", malformed)
    with pytest.raises(HttpFailure, match="protocol_error"):
        await r.read("items", {"x": [1]}, realtime=False)
    r = Reader(spec({"type": "bearer", "secret": "missing"}), {}, EgressPolicy("single"))
    with pytest.raises(HttpFailure, match="auth_failed"):
        await r.read("items", {})


@pytest.mark.req("06:C-21")
@pytest.mark.asyncio
async def test_body_offset_paging_and_cross_origin_strip(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def response(policy: EgressPolicy, method: str, url: str, **kwargs: Any) -> JsonResponse:
        nonlocal calls
        calls += 1
        assert kwargs["body"] == {"offset": calls - 1, "limit": 1}
        return JsonResponse(200, [{"id": calls}], (), None)

    monkeypatch.setattr(reader, "request_json", response)
    r = Reader(
        spec(
            {"type": "none"},
            method="POST",
            safe=True,
            body={},
            pagination={
                "type": "offset",
                "in": "body",
                "offset_param": "offset",
                "limit_param": "limit",
                "limit": 1,
            },
        ),
        {},
        EgressPolicy("single"),
    )
    truncated = await r.read("items", {}, max_rows=2)
    assert truncated.truncated and len(truncated.records) == 2
    calls = 0

    async def next_response(
        policy: EgressPolicy, method: str, url: str, **kwargs: Any
    ) -> JsonResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            assert dict(httpx.URL(url).params)["secret"] == "sample"  # noqa: S105 -- fixture only.
            return JsonResponse(
                200,
                {"records": [{"id": 1}], "next": "https://other.test/next?secret=sample"},
                (),
                None,
            )
        assert "secret" not in httpx.URL(url).params and not kwargs["headers"]
        return JsonResponse(200, {"records": [{"id": 2}], "next": None}, (), None)

    monkeypatch.setattr(reader, "request_json", next_response)
    s = spec(
        {"type": "api_key", "in": "query", "name": "secret", "secret": "token"},
        records_path="$.records",
        pagination={"type": "next_url", "next_url_path": "$.next"},
    )
    s["follow_redirects"] = {"allowed_hosts": ["other.test"]}
    r = Reader(s, {"token": Secret("sample")}, EgressPolicy("single"))
    assert (await r.read("items", {})).pages == 2
