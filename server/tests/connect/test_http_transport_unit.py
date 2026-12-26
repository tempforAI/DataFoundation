from __future__ import annotations

import gzip
import ipaddress
from collections.abc import AsyncIterator
from typing import Any, cast

import httpx
import pytest

from datafoundation.connect.egress import EgressDenied, EgressPolicy, PinnedTarget
from datafoundation.connect.http import transport
from datafoundation.connect.http.transport import HttpFailure, Limits, request_json

POLICY = EgressPolicy("single")


class Bytes(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data


def response(status: int = 200, body: bytes = b'{"ok":true}', **headers: str) -> httpx.Response:
    return httpx.Response(
        status, headers={"content-type": "application/json", **headers}, stream=Bytes(body)
    )


@pytest.fixture
def mock(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    sequence: list[Any] = []

    async def pin(policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
        if host == "blocked.test":
            raise EgressDenied("egress_blocked", "test")
        return PinnedTarget(host, ipaddress.ip_address("8.8.8.8"), port)

    async def handle(req: httpx.Request) -> httpx.Response:
        item = sequence.pop(0)
        assert req.url.host == "8.8.8.8"
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return cast(httpx.Response, item(req))
        return cast(httpx.Response, item)

    def inner(**kwargs: Any) -> httpx.MockTransport:
        assert kwargs["trust_env"] is False
        assert kwargs["retries"] == 0
        return httpx.MockTransport(handle)

    monkeypatch.setattr(transport, "pin_target", pin)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", inner)
    return sequence


@pytest.mark.security
@pytest.mark.req("06:C-24")
@pytest.mark.asyncio
async def test_mock_pinned_request_and_redirect(mock: list[Any]) -> None:
    def first(req: httpx.Request) -> httpx.Response:
        assert req.headers["Host"] == "fixture.test"
        assert req.extensions["sni_hostname"] == "fixture.test"
        assert req.headers["Authorization"] == "Bearer synthetic-secret"
        return response(302, b"", location="https://next.test/path?key=synthetic-secret&n=2")

    def second(req: httpx.Request) -> httpx.Response:
        assert req.headers["Host"] == "next.test"
        assert req.extensions["sni_hostname"] == "next.test"
        assert "authorization" not in req.headers
        assert "x-api-key" not in req.headers
        assert dict(req.url.params) == {"n": "2"}
        return response(
            200, b'{"ok":true}', link='<https://next.test/page>; rel="next"', **{"retry-after": "1"}
        )

    mock.extend([first, second])
    result = await request_json(
        POLICY,
        "GET",
        "https://fixture.test",
        headers={"Authorization": "Bearer synthetic-secret", "X-API-Key": "secret"},
        limits=Limits(redirects=1, allowed_hosts=("next.test",)),
        auth_query=frozenset({"key"}),
    )
    assert result.data == {"ok": True} and result.retry_after == "1" and result.links


@pytest.mark.security
@pytest.mark.req("06:C-24")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data,headers,category",
    [
        (b"not-json", {}, "protocol_error"),
        (b"{}", {"content-type": "text/html"}, "protocol_error"),
        (b"{}", {"content-encoding": "br"}, "protocol_error"),
        (gzip.compress(b"x" * 10000), {"content-encoding": "gzip"}, "http_response_too_large"),
        (gzip.compress(b"{}")[:-2], {"content-encoding": "gzip"}, "protocol_error"),
        (b"bad-gzip", {"content-encoding": "gzip"}, "protocol_error"),
        (b"x" * 3000, {}, "http_response_too_large"),
        (b"{}", {"x-large": "x" * 65536}, "http_response_too_large"),
    ],
)
async def test_read_rejects_limits_and_protocol(
    mock: list[Any], data: bytes, headers: dict[str, str], category: str
) -> None:
    mock.append(response(200, data, **headers))
    with pytest.raises(HttpFailure, match=category):
        await request_json(POLICY, "GET", "https://fixture.test", limits=Limits(max_bytes=2000))


@pytest.mark.req("06:C-24")
@pytest.mark.asyncio
async def test_response_success_gzip_and_nonjson_status(mock: list[Any]) -> None:
    mock.extend(
        [
            response(200, gzip.compress(b'{"x":1}'), **{"content-encoding": "gzip"}),
            response(204, b""),
            response(401, b"not json", **{"content-type": "text/plain"}),
        ]
    )
    assert (await request_json(POLICY, "GET", "https://fixture.test")).data == {"x": 1}
    assert (await request_json(POLICY, "GET", "https://fixture.test")).data is None
    assert (await request_json(POLICY, "GET", "https://fixture.test")).status == 401


@pytest.mark.security
@pytest.mark.req("06:C-21")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,location,method,limits",
    [
        (302, "https://fixture.test/next", "GET", Limits()),
        (302, "https://fixture.test/next", "POST", Limits(redirects=1)),
        (302, "http://fixture.test/next", "GET", Limits(redirects=1)),
        (302, "https://wrong.test/next", "GET", Limits(redirects=1)),
        (307, "https://next.test/next", "POST", Limits(redirects=1, allowed_hosts=("next.test",))),
        (302, "", "GET", Limits(redirects=1)),
        (304, "", "GET", Limits(redirects=1)),
    ],
)
async def test_redirect_denial(
    mock: list[Any], status: int, location: str, method: str, limits: Limits
) -> None:
    mock.append(response(status, b"", **({"location": location} if location else {})))
    with pytest.raises(HttpFailure, match="protocol_error"):
        await request_json(POLICY, method, "https://fixture.test", limits=limits)


@pytest.mark.security
@pytest.mark.req("06:C-23")
@pytest.mark.asyncio
async def test_redirect_307_and_pinned_failures(mock: list[Any]) -> None:
    def second(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST" and req.content == b'{"safe":true}'
        return response()

    mock.extend([response(307, b"", location="/again"), second])
    await request_json(
        POLICY, "POST", "https://fixture.test", body={"safe": True}, limits=Limits(redirects=1)
    )
    for exc, category in (
        (httpx.ConnectError("secret"), "connect_failed"),
        (httpx.ReadTimeout("secret"), "timeout"),
        (httpx.ProtocolError("secret"), "protocol_error"),
    ):
        mock.append(exc)
        with pytest.raises(HttpFailure, match=category):
            await request_json(POLICY, "GET", "https://fixture.test")
    with pytest.raises(HttpFailure, match="egress_blocked"):
        await request_json(POLICY, "GET", "https://blocked.test")
    for kwargs in (
        {"headers": {"Host": "wrong"}},
        {"ca_pem": "bad"},
        {"ca_pem": "x" * 65537},
        {"form": {"x": "1"}, "body": {"x": 1}},
    ):
        with pytest.raises(HttpFailure, match="protocol_error"):
            await request_json(POLICY, "GET", "https://fixture.test", **kwargs)
    with pytest.raises(HttpFailure, match="protocol_error"):
        await request_json(POLICY, "TRACE", "https://fixture.test")
    with pytest.raises(ValueError):
        Limits(max_bytes=0)


@pytest.mark.req("06:C-48")
@pytest.mark.security
def test_credential_slots_validation_and_wrong_kind() -> None:
    from uuid import uuid4

    from datafoundation.config import Secret
    from datafoundation.connect.credentials import credential_aad
    from datafoundation.connect.http.credentials import seal_slots, unseal_slots
    from datafoundation.store.sealing import DecryptError, seal
    from tests.support.env import random_key
    from tests.support.source_epoch import synthetic_ring

    master = Secret(random_key())
    tenant, source = uuid4(), uuid4()
    for values in ({}, {"bad key": Secret("x")}, {"okay": Secret("x" * 16385)}):
        with pytest.raises(ValueError):
            seal_slots(synthetic_ring(master), tenant, source, 1, values)
    for payload in (
        b'{"kind":"db","slots":{"x":"a"}}',
        b'{"kind":"http_api","slots":{"bad key":1}}',
    ):
        invalid = seal(master, payload, credential_aad(tenant, source, 1))
        with pytest.raises(DecryptError):
            unseal_slots(synthetic_ring(master), tenant, source, 1, invalid)


@pytest.mark.asyncio
@pytest.mark.security
async def test_epoch_guard_stops_second_actual_redirect_hop(mock: list[Any]) -> None:
    current = True
    checks = 0

    async def authorize() -> None:
        nonlocal checks
        checks += 1
        if not current:
            raise HttpFailure("permission_denied")

    def first(req: httpx.Request) -> httpx.Response:
        nonlocal current
        assert req.headers["Authorization"] == "Bearer synthetic"
        current = False
        return response(302, b"", location="https://fixture.test/next")

    mock.extend([first, response()])
    with pytest.raises(HttpFailure, match="permission_denied"):
        await request_json(
            POLICY,
            "GET",
            "https://fixture.test",
            headers={"Authorization": "Bearer synthetic"},
            limits=Limits(redirects=1),
            authorize=authorize,
        )
    assert checks == 2 and len(mock) == 1
