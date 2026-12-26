"""Pinned one-shot HTTP, explicit redirects, bounded raw/gzip JSON."""

from __future__ import annotations

import asyncio
import json
import ssl
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from datafoundation.connect.egress import EgressDenied, EgressPolicy, pin_target

MAX_HEADERS = 64 * 1024
MAX_BODY = 50 * 1024 * 1024
MAX_URL = 8192
FORBIDDEN = {
    "host",
    "content-length",
    "transfer-encoding",
    "cookie",
    "connection",
    "proxy-authorization",
    "proxy-authenticate",
    "upgrade",
    "te",
    "trailer",
}


class HttpFailure(RuntimeError):
    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(category)


def checked_url(value: str) -> httpx.URL:
    if (
        not isinstance(value, str)
        or len(value) > MAX_URL
        or any(ord(c) <= 32 or ord(c) == 127 or c == "\\" for c in value)
    ):
        raise HttpFailure("protocol_error")
    try:
        parsed = urlsplit(value)
        url = httpx.URL(value)
        if (
            parsed.scheme not in ("https", "http")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "#" in value
            or not url.raw_host
            or "%" in parsed.netloc
        ):
            raise ValueError
        _ = parsed.port
    except (ValueError, httpx.InvalidURL):
        raise HttpFailure("protocol_error") from None
    return url


def origin(url: httpx.URL) -> tuple[str, str, int]:
    return url.scheme, url.host, url.port or (443 if url.scheme == "https" else 80)


class PinnedTransport(httpx.AsyncBaseTransport):
    """New transport per hop prevents cross-host TLS pooling on shared IPs."""

    def __init__(
        self,
        policy: EgressPolicy,
        tls: ssl.SSLContext,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.policy = policy
        self.authorize = authorize
        self.inner = httpx.AsyncHTTPTransport(
            verify=tls,
            trust_env=False,
            retries=0,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        _, host, port = origin(request.url)
        target = await pin_target(self.policy, host, port)
        if self.authorize is not None:
            await self.authorize()
        # httpcore's locked version passes sni_hostname to start_tls, preserving
        # hostname authentication even though the connection address is numeric.
        pinned = request.url.copy_with(host=str(target.ip), port=port)
        headers = request.headers.copy()
        headers["Host"] = request.url.netloc.decode("ascii")
        extensions = dict(request.extensions)
        extensions["sni_hostname"] = target.host
        outgoing = httpx.Request(
            request.method, pinned, headers=headers, stream=request.stream, extensions=extensions
        )
        return await self.inner.handle_async_request(outgoing)

    async def aclose(self) -> None:
        await self.inner.aclose()


@dataclass(frozen=True)
class Limits:
    max_bytes: int = 10 * 1024 * 1024
    connect_seconds: float = 10
    read_seconds: float = 30
    total_seconds: float = 8
    redirects: int = 0
    allowed_hosts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not (
            1 <= self.max_bytes <= MAX_BODY
            and 0 < self.connect_seconds <= 10
            and 0 < self.read_seconds <= 120
            and 0 < self.total_seconds <= 120
            and 0 <= self.redirects <= 3
            and len(self.allowed_hosts) <= 10
        ):
            raise ValueError("invalid HTTP limits")


@dataclass(frozen=True)
class JsonResponse:
    status: int
    data: Any
    links: tuple[str, ...]
    retry_after: str | None


def _headers(headers: httpx.Headers) -> None:
    if sum(len(k) + len(v) + 4 for k, v in headers.raw) > MAX_HEADERS:
        raise HttpFailure("http_response_too_large")


async def _read(response: httpx.Response, max_bytes: int) -> Any:
    _headers(response.headers)
    if response.status_code == 204:
        return None
    mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if mime != "application/json" and not mime.endswith("+json"):
        raise HttpFailure("protocol_error")
    encoding = response.headers.get("content-encoding", "identity").lower().strip()
    if encoding not in {"identity", "gzip"}:
        raise HttpFailure("protocol_error")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    expanded = bytearray()
    wire = 0
    try:
        async for chunk in response.aiter_raw(chunk_size=8192):
            wire += len(chunk)
            if wire > max_bytes:
                raise HttpFailure("http_response_too_large")
            remainder = max_bytes - len(expanded)
            block = decoder.decompress(chunk, remainder + 1) if decoder else chunk
            expanded.extend(block)
            if len(expanded) > max_bytes or (decoder and decoder.unconsumed_tail):
                raise HttpFailure("http_response_too_large")
        if decoder and (not decoder.eof or decoder.unused_data):
            raise HttpFailure("protocol_error")
        if decoder and len(expanded) > wire * 100:
            raise HttpFailure("http_response_too_large")
        return json.loads(expanded)
    except (UnicodeError, ValueError, RecursionError, zlib.error):
        raise HttpFailure("protocol_error") from None


def _strip_cross_origin(
    headers: dict[str, str], next_url: httpx.URL, auth_query: frozenset[str]
) -> httpx.URL:
    # Drop every configured header, not merely Authorization: custom API key
    # headers are credentials too. Keep only our content type for bodyless GET.
    headers.clear()
    return next_url.copy_with(
        params=[(k, v) for k, v in next_url.params.multi_items() if k not in auth_query]
    )


async def request_json(
    policy: EgressPolicy,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: Any = None,
    form: dict[str, str] | None = None,
    limits: Limits = Limits(),
    auth_query: frozenset[str] = frozenset(),
    ca_pem: str | None = None,
    authorize: Callable[[], Awaitable[None]] | None = None,
) -> JsonResponse:
    if form is not None and body is not None:
        raise HttpFailure("protocol_error")
    url_now = checked_url(url)
    initial = origin(url_now)
    current_headers = dict(headers or {})
    if any(k.lower() in FORBIDDEN or k.lower().startswith("proxy-") for k in current_headers):
        raise HttpFailure("protocol_error")
    if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
        raise HttpFailure("protocol_error")
    tls = ssl.create_default_context()
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    if ca_pem:
        if len(ca_pem.encode()) > 65536:
            raise HttpFailure("protocol_error")
        try:
            tls.load_verify_locations(cadata=ca_pem)
        except (ssl.SSLError, ValueError):
            raise HttpFailure("protocol_error") from None
    try:
        async with asyncio.timeout(limits.total_seconds):
            for hop in range(limits.redirects + 1):
                async with httpx.AsyncClient(
                    transport=(
                        PinnedTransport(policy, tls)
                        if authorize is None
                        else PinnedTransport(policy, tls, authorize)
                    ),
                    trust_env=False,
                    follow_redirects=False,
                    timeout=httpx.Timeout(limits.read_seconds, connect=limits.connect_seconds),
                    headers={"Accept": "application/json", "Accept-Encoding": "gzip, identity"},
                ) as client:
                    async with client.stream(
                        method, url_now, headers=current_headers, json=body, data=form
                    ) as response:
                        _headers(response.headers)
                        if response.status_code in (301, 302, 303, 307, 308):
                            if hop == limits.redirects or (
                                method != "GET" and response.status_code in (301, 302, 303)
                            ):
                                raise HttpFailure("protocol_error")
                            target = response.headers.get("location")
                            if not target:
                                raise HttpFailure("protocol_error")
                            next_url = checked_url(str(url_now.join(target)))
                            old_origin, new_origin = origin(url_now), origin(next_url)
                            if old_origin[0] == "https" and new_origin[0] != "https":
                                raise HttpFailure("protocol_error")
                            if new_origin != old_origin:
                                if (
                                    new_origin[1] != initial[1]
                                    and new_origin[1] not in limits.allowed_hosts
                                ):
                                    raise HttpFailure("protocol_error")
                                # Never forward an authenticated write body across origins.
                                if method != "GET" or body is not None or form is not None:
                                    raise HttpFailure("protocol_error")
                                next_url = _strip_cross_origin(
                                    current_headers, next_url, auth_query
                                )
                            url_now = next_url
                            continue
                        if 300 <= response.status_code < 400:
                            raise HttpFailure("protocol_error")
                        data = (
                            await _read(response, limits.max_bytes)
                            if 200 <= response.status_code < 300
                            else None
                        )
                        return JsonResponse(
                            response.status_code,
                            data,
                            tuple(response.headers.get_list("link")),
                            response.headers.get("retry-after"),
                        )
    except EgressDenied as exc:
        raise HttpFailure(exc.category) from None
    except (TimeoutError, httpx.TimeoutException):
        raise HttpFailure("timeout") from None
    except httpx.ConnectError:
        raise HttpFailure("connect_failed") from None
    except (httpx.HTTPError, ValueError, ssl.SSLError):
        raise HttpFailure("protocol_error") from None
    raise HttpFailure("protocol_error")
