"""Sequential bounded HTTP read endpoints; output is not an authorization grant."""

from __future__ import annotations

import asyncio
import base64
import copy
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy

from .spec import _MISSING, SpecFailure, _validate, json_path, render, validate_spec
from .transport import HttpFailure, JsonResponse, Limits, checked_url, origin, request_json


@dataclass(frozen=True)
class ReadResult:
    records: tuple[dict[str, Any], ...]
    truncated: bool
    pages: int


def _basic(username: str, password: str) -> str:
    if ":" in username:
        raise HttpFailure("auth_failed")
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def _status(status: int) -> None:
    if status == 401:
        raise HttpFailure("auth_failed")
    if status == 403:
        raise HttpFailure("permission_denied")
    if status == 404:
        raise HttpFailure("database_not_found")
    if not 200 <= status < 300:
        raise HttpFailure("upstream_error")


def _retry_seconds(value: str | None, clock: Clock) -> float:
    if not value:
        return 0
    try:
        if value.isdigit():
            return max(0, int(value))
        return max(0, (parsedate_to_datetime(value) - clock.now()).total_seconds())
    except (ValueError, OverflowError, TypeError):
        return 0


def _jsonlike_schema(schema: Any, depth: int = 0) -> None:
    # Do not run arbitrary user regex or remote refs from parameter schemas.
    if depth > 8 or not isinstance(schema, dict):
        raise SpecFailure("/params")
    allowed = {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "enum",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "items",
        "minItems",
        "maxItems",
        "description",
    }
    if set(schema) - allowed:
        raise SpecFailure("/params")
    if schema.get("type") == "object" and schema.get("additionalProperties") is not False:
        raise SpecFailure("/params")
    for child in schema.get("properties", {}).values():
        _jsonlike_schema(child, depth + 1)
    if "items" in schema:
        _jsonlike_schema(schema["items"], depth + 1)


class Reader:
    """One instance per trusted source/credential version, per process.

    Use the same Reader for requests to preserve its semaphore, token and rate
    limits. Caller is responsible for version invalidation and source ACL/RLS.
    """

    def __init__(
        self,
        spec: dict[str, Any],
        slots: dict[str, Secret],
        policy: EgressPolicy,
        *,
        ca_pem: str | None = None,
        concurrency: int = 2,
        clock: Clock = SYSTEM_CLOCK,
    ) -> None:
        validate_spec(spec)
        if type(concurrency) is not int or not 1 <= concurrency <= 16:
            raise ValueError("invalid concurrency")
        for ep in spec.get("read_endpoints", []):
            if "params" in ep:
                _jsonlike_schema(ep["params"])
        self._spec = copy.deepcopy(spec)
        self._slots = dict(slots)
        self._policy = policy
        self._ca_pem = ca_pem
        self._clock = clock
        self._sem = asyncio.Semaphore(concurrency)
        self._rate_lock = asyncio.Lock()
        self._oauth_lock = asyncio.Lock()
        rate = spec.get("rate_limit", {})
        self._rate: float = rate.get("requests_per_second", 5)
        self._burst: float = rate.get("burst", 5)
        self._tokens = self._burst
        self._last = clock.now()
        self._token: Secret | None = None
        self._expires: datetime | None = None

    def matches_credentials(self, slots: dict[str, Secret]) -> bool:
        """Never expose cached secret bytes to the caller."""
        return self._slots == slots

    async def _rate_limit(self) -> None:
        async with self._rate_lock:
            while True:
                now = self._clock.now()
                elapsed = max(0, (now - self._last).total_seconds())
                self._tokens = min(self._burst, self._tokens + elapsed * self._rate)
                self._last = now
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                await asyncio.sleep((1 - self._tokens) / self._rate)

    def _limits(self, realtime: bool, timeout: float) -> Limits:
        t = self._spec.get("timeouts", {})
        redirect = self._spec.get("follow_redirects", {})
        max_bytes = self._spec.get("response_limits", {}).get("max_bytes", 10 * 1024 * 1024)
        return Limits(
            max_bytes=min(max_bytes, 2 * 1024 * 1024) if realtime else max_bytes,
            connect_seconds=t.get("connect_ms", 10000) / 1000,
            read_seconds=t.get("read_ms", 30000) / 1000,
            total_seconds=timeout,
            redirects=redirect.get("max_hops", 0),
            allowed_hosts=tuple(h.lower() for h in redirect.get("allowed_hosts", [])),
        )

    def _slot(self, auth: dict[str, Any]) -> str:
        try:
            return self._slots[auth["secret"]].reveal()
        except KeyError:
            raise HttpFailure("auth_failed") from None

    async def _oauth(
        self,
        auth: dict[str, Any],
        limits: Limits,
        force: bool = False,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        async with self._oauth_lock:
            if authorize is not None:
                await authorize()
            if (
                not force
                and self._token is not None
                and self._expires
                and self._clock.now() < self._expires
            ):
                return self._token.reveal()
            req = auth.get("request", {})
            fields = dict(req.get("extra_params", {}))
            headers: dict[str, str] = {}
            if req.get("grant_type", "client_credentials") is not None:
                fields["grant_type"] = req.get("grant_type", "client_credentials")
            for k in ("scope", "audience"):
                if k in auth:
                    fields[k] = auth[k]
            if auth.get("client_auth", "body") == "basic":
                headers["Authorization"] = _basic(auth["client_id"], self._slot(auth))
            else:
                fields[req.get("client_id_field", "client_id")] = auth["client_id"]
                fields[req.get("client_secret_field", "client_secret")] = self._slot(auth)
            url = checked_url(auth["token_url"])
            method = req.get("method", "POST")
            format = req.get("format", "form")
            body = None
            form = None
            if format == "query":
                url = url.copy_merge_params(fields)
            elif method == "GET":
                raise HttpFailure("protocol_error")
            elif format == "json":
                body = fields
            else:
                form = fields
            await self._rate_limit()
            if authorize is not None:
                await authorize()
            # Token endpoint redirects are deliberately disabled: never forward
            # an application secret to another endpoint.
            result = await request_json(
                self._policy,
                method,
                str(url),
                headers=headers,
                body=body,
                form=form,
                limits=Limits(
                    max_bytes=limits.max_bytes,
                    connect_seconds=limits.connect_seconds,
                    read_seconds=limits.read_seconds,
                    total_seconds=limits.total_seconds,
                ),
                auth_query=frozenset(fields),
                ca_pem=self._ca_pem,
                authorize=authorize,
            )
            if authorize is not None:
                await authorize()
            _status(result.status)
            response = auth.get("response", {})
            token = json_path(result.data, response.get("access_token_path", "$.access_token"))
            ttl = json_path(result.data, response.get("expires_in_path", "$.expires_in"))
            if ttl is None:
                ttl = response.get("default_ttl_seconds", 3600)
            if (
                not isinstance(token, str)
                or not token
                or len(token) > 16384
                or type(ttl) not in (int, float)
                or not math.isfinite(ttl)
                or ttl <= 0
            ):
                raise HttpFailure("auth_failed")
            self._token = Secret(token)
            self._expires = self._clock.now() + timedelta(seconds=max(0, min(ttl, 86400) - 60))
            return token

    async def _auth(
        self,
        headers: dict[str, str],
        query: dict[str, Any],
        limits: Limits,
        *,
        force: bool,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> frozenset[str]:
        auth = self._spec["auth"]
        kind = auth["type"]
        if kind == "none":
            return frozenset()
        if kind == "bearer":
            headers["Authorization"] = "Bearer " + self._slot(auth)
        elif kind == "basic":
            headers["Authorization"] = _basic(auth["username"], self._slot(auth))
        else:
            if kind == "oauth2_client_credentials":
                inject = auth.get("inject", {})
                loc, name = inject.get("in", "header"), inject.get("name", "Authorization")
                value = inject.get("prefix", "Bearer ") + await self._oauth(
                    auth, limits, force, authorize
                )
            else:
                loc, name, value = auth["in"], auth["name"], self._slot(auth)
            if loc == "header":
                headers[name] = value
            else:
                query[name] = value
                return frozenset({name})
        return frozenset()

    async def _page(
        self,
        endpoint: dict[str, Any],
        url: httpx.URL,
        headers: dict[str, str],
        body: Any,
        query: dict[str, Any],
        limits: Limits,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> JsonResponse:
        retry = self._spec.get("retry", {})
        statuses = retry.get("retry_on_status", [429, 502, 503, 504])
        safe = endpoint["method"] == "GET" or endpoint.get("safe", False)
        max_attempts = retry.get("max_attempts", 3) if safe else 1
        refreshed = False
        for attempt in range(max_attempts):
            current_headers, current_query = dict(headers), dict(query)
            auth_query: frozenset[str] = frozenset()
            base = checked_url(self._spec["base_url"])
            if origin(url) == origin(base):
                auth_query = await self._auth(
                    current_headers, current_query, limits, force=False, authorize=authorize
                )
            else:
                current_headers.clear()
                # Server-supplied pagination hosts must not receive credentials.
                current_query.clear()
                auth = self._spec["auth"]
                injection = auth.get("inject", auth)
                if injection.get("in") == "query":
                    name = injection.get("name")
                    url = url.copy_with(
                        params=[(k, v) for k, v in url.params.multi_items() if k != name]
                    )
            await self._rate_limit()
            if authorize is not None:
                await authorize()
            try:
                response = await request_json(
                    self._policy,
                    endpoint["method"],
                    str(url.copy_merge_params(current_query)),
                    headers=current_headers,
                    body=body,
                    limits=limits,
                    auth_query=auth_query,
                    ca_pem=self._ca_pem,
                    authorize=authorize,
                )
                if authorize is not None:
                    await authorize()
                if (
                    response.status == 401
                    and self._spec["auth"]["type"] == "oauth2_client_credentials"
                    and not refreshed
                    and safe
                    and origin(url) == origin(base)
                ):
                    refreshed = True
                    await self._oauth(self._spec["auth"], limits, True, authorize)
                    current_headers, current_query = dict(headers), dict(query)
                    auth_query = await self._auth(
                        current_headers, current_query, limits, force=False, authorize=authorize
                    )
                    await self._rate_limit()
                    if authorize is not None:
                        await authorize()
                    response = await request_json(
                        self._policy,
                        endpoint["method"],
                        str(url.copy_merge_params(current_query)),
                        headers=current_headers,
                        body=body,
                        limits=limits,
                        auth_query=auth_query,
                        ca_pem=self._ca_pem,
                        authorize=authorize,
                    )
                    if authorize is not None:
                        await authorize()
                if response.status not in statuses or attempt + 1 == max_attempts:
                    return response
                retry_after = _retry_seconds(response.retry_after, self._clock)
            except HttpFailure as exc:
                if (
                    exc.category not in {"connect_failed", "dns_failed", "timeout"}
                    or attempt + 1 == max_attempts
                ):
                    raise
                retry_after = 0
            initial = retry.get("backoff_initial_ms", 1000) / 1000
            ceiling = retry.get("backoff_max_ms", 30000) / 1000
            await asyncio.sleep(min(ceiling, max(initial * 2**attempt, retry_after)))
        raise HttpFailure("upstream_error")

    async def read(
        self,
        key: str,
        params: dict[str, Any],
        *,
        realtime: bool = True,
        max_rows: int = 1000,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> ReadResult:
        endpoint = next((e for e in self._spec.get("read_endpoints", []) if e["key"] == key), None)
        if endpoint is None:
            raise HttpFailure("protocol_error")
        rt = endpoint.get("realtime", {})
        if realtime and (
            not rt.get("enabled") or (endpoint["method"] != "GET" and not endpoint.get("safe"))
        ):
            raise HttpFailure("api_dataset_not_queryable")
        schema = endpoint.get("params", {"type": "object", "additionalProperties": False})
        try:
            _validate(params, schema)
        except SpecFailure as exc:
            raise SpecFailure(exc.pointer, "api_params_invalid") from None
        timeout = rt.get("timeout_ms", 8000) / 1000 if realtime else 120
        pages = (
            min(endpoint.get("max_pages", 10000), rt.get("max_pages", 1))
            if realtime
            else endpoint.get("max_pages", 10000)
        )
        rows = min(max_rows, rt.get("max_rows", 50)) if realtime else max_rows
        if not 1 <= rows <= 100000:
            raise ValueError("invalid row cap")
        try:
            async with asyncio.timeout(timeout), self._sem:
                return await self._read(
                    endpoint, params, self._limits(realtime, timeout), pages, rows, authorize
                )
        except TimeoutError:
            raise HttpFailure("timeout") from None

    async def _read(
        self,
        ep: dict[str, Any],
        params: dict[str, Any],
        limits: Limits,
        page_cap: int,
        row_cap: int,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> ReadResult:
        header_values = {**self._spec.get("default_headers", {}), **ep.get("headers", {})}
        headers = render(header_values, params, mode="header")
        query = render(
            {**self._spec.get("default_query", {}), **ep.get("query", {})}, params, mode="query"
        )
        body = render(ep.get("body"), params)
        if body is _MISSING:
            body = None
        path = render(ep["path"], params, mode="path")
        base = checked_url(self._spec["base_url"])
        url = checked_url(str(base).rstrip("/") + path)
        pagination = ep.get("pagination", {"type": "none"})
        kind = pagination["type"]
        counter = pagination.get("start", 1 if kind == "page" else 0)
        seen: set[str] = set()
        records: list[dict[str, Any]] = []
        for page in range(1, page_cap + 1):
            paging = query if pagination.get("in", "query") == "query" else body
            if kind in ("offset", "page", "cursor") and not isinstance(paging, dict):
                raise HttpFailure("protocol_error")
            if kind == "offset":
                paging[pagination["offset_param"]] = counter
                paging[pagination["limit_param"]] = pagination["limit"]
            elif kind == "page":
                paging[pagination["page_param"]] = counter
                if pagination.get("size_param"):
                    paging[pagination["size_param"]] = pagination["size"]
            response = await self._page(ep, url, headers, body, query, limits, authorize)
            _status(response.status)
            check = ep.get("error_check", self._spec.get("error_check"))
            if check is not None:
                actual = json_path(response.data, check["path"])
                if not any(type(actual) is type(v) and actual == v for v in check["ok_values"]):
                    raise HttpFailure("upstream_error")
            values = json_path(response.data, ep.get("records_path", "$"))
            if not isinstance(values, list) or any(not isinstance(v, dict) for v in values):
                raise HttpFailure("protocol_error")
            remaining = row_cap - len(records)
            records.extend(values[:remaining])
            if not values or kind == "none":
                return ReadResult(tuple(records), len(values) > remaining, page)
            if kind in ("offset", "page"):
                size = pagination["limit" if kind == "offset" else "size"]
                total = (
                    json_path(response.data, pagination["total_path"])
                    if pagination.get("total_path")
                    else None
                )
                total_pages = (
                    json_path(response.data, pagination["total_pages_path"])
                    if pagination.get("total_pages_path")
                    else None
                )
                if (
                    len(values) < size
                    or (type(total) is int and len(records) >= total)
                    or (type(total_pages) is int and counter >= total_pages)
                ):
                    return ReadResult(tuple(records), len(values) > remaining, page)
                counter += size if kind == "offset" else 1
            elif kind == "cursor":
                cursor = json_path(response.data, pagination["cursor_path"])
                if cursor in (None, ""):
                    return ReadResult(tuple(records), len(values) > remaining, page)
                if not isinstance(cursor, (str, int)):
                    raise HttpFailure("protocol_error")
                marker = str(cursor)
                if marker in seen:
                    raise HttpFailure("pagination_loop")
                seen.add(marker)
                paging[pagination["cursor_param"]] = cursor
            else:
                next_url = None
                if kind == "next_url":
                    next_url = json_path(response.data, pagination["next_url_path"])
                else:
                    for line in response.links:
                        for link in httpx.Headers({"Link": line}).get_list("link"):
                            # httpx's Link parser is exposed on Response.
                            for entry in httpx.Response(200, headers={"Link": link}).links.values():
                                if entry.get("rel") == pagination.get("rel", "next"):
                                    next_url = entry.get("url")
                if next_url in (None, ""):
                    return ReadResult(tuple(records), len(values) > remaining, page)
                if not isinstance(next_url, str):
                    raise HttpFailure("protocol_error")
                next_target = checked_url(str(url.join(next_url)))
                if next_target.scheme != base.scheme or (
                    next_target.host != base.host and next_target.host not in limits.allowed_hosts
                ):
                    raise HttpFailure("protocol_error")
                marker = str(next_target)
                if marker in seen:
                    raise HttpFailure("pagination_loop")
                seen.add(marker)
                url, query = next_target, {}
                if origin(url) != origin(base) and (ep["method"] != "GET" or body is not None):
                    raise HttpFailure("protocol_error")
            if len(records) >= row_cap:
                return ReadResult(tuple(records), True, page)
        return ReadResult(tuple(records), True, page_cap)
