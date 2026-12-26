"""Trusted HTTP write adapter; preflight GET and at-most-one dispatched write.

Caller must have performed current action authorization, frozen parameter
validation and a durable execution marker. No user request is routed directly.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast

import httpx

from datafoundation.actions.params import ActionFailure, canonical
from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy

from .reader import Reader
from .spec import _MISSING, SpecFailure, json_path, render
from .transport import HttpFailure, Limits, checked_url, request_json


@dataclass(frozen=True)
class HttpPreview:
    method: str
    path: str
    body_digest: str | None


@dataclass(frozen=True)
class HttpOutcome:
    status: str
    code: str = ""
    http_status: int | None = None


class HttpAction:
    def __init__(
        self,
        spec: dict[str, Any],
        slots: dict[str, Secret],
        policy: EgressPolicy,
        *,
        ca_pem: str | None = None,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.reader = Reader(spec, slots, policy, ca_pem=ca_pem)
        self.spec = self.reader._spec
        self.policy = policy
        self.ca_pem = ca_pem
        self.authorize = authorize

    def _endpoint(self, key: str) -> dict[str, Any]:
        for item in self.spec.get("write_endpoints", []):
            if item["key"] == key:
                return cast(dict[str, Any], item)
        raise ActionFailure("action_target_not_found")

    def _render(
        self, endpoint: dict[str, Any], params: dict[str, Any]
    ) -> tuple[httpx.URL, dict[str, str], dict[str, Any], Any]:
        try:
            path = render(endpoint["path"], params, mode="path")
            headers = render(
                {**self.spec.get("default_headers", {}), **endpoint.get("headers", {})},
                params,
                mode="header",
            )
            query = render(
                {**self.spec.get("default_query", {}), **endpoint.get("query", {})},
                params,
                mode="query",
            )
            body = render(endpoint.get("body"), params)
            if body is _MISSING:
                body = None
            url = checked_url(self.spec["base_url"].rstrip("/") + path)
        except (SpecFailure, HttpFailure):
            raise ActionFailure("action_params_invalid") from None
        return url, headers, query, body

    def _limits(self, endpoint: dict[str, Any]) -> Limits:
        ttl = endpoint.get("timeout_ms", 10000) / 1000
        base = self.reader._limits(False, ttl)
        # A redirect can be a second dispatched mutation. For actions the
        # conservative phase-one adapter never follows a redirect.
        return Limits(
            max_bytes=base.max_bytes,
            connect_seconds=base.connect_seconds,
            read_seconds=base.read_seconds,
            total_seconds=base.total_seconds,
        )

    async def preview(self, key: str, params: dict[str, Any]) -> HttpPreview:
        endpoint = self._endpoint(key)
        url, _, _, body = self._render(endpoint, params)
        check = endpoint.get("existence_check")
        if check is not None:
            target = {**check, "method": "GET"}
            check_url, headers, query, _ = self._render(target, params)
            limits = self._limits(endpoint)
            try:
                async with asyncio.timeout(limits.total_seconds):
                    auth = await self.reader._auth(
                        headers, query, limits, force=False, authorize=self.authorize
                    )
                    await self.reader._rate_limit()
                    if self.authorize is not None:
                        await self.authorize()
                    result = await request_json(
                        self.policy,
                        "GET",
                        str(check_url.copy_merge_params(query)),
                        headers=headers,
                        limits=limits,
                        auth_query=auth,
                        ca_pem=self.ca_pem,
                        authorize=self.authorize,
                    )
            except (HttpFailure, TimeoutError):
                raise ActionFailure("action_target_not_found") from None
            if result.status not in check.get("expect_status", [200]):
                raise ActionFailure("action_target_not_found")
        # Don't expose rendered query, path parameters, user headers or body.
        # Only declared path template and body digest are confirmation metadata.
        return HttpPreview(
            endpoint["method"],
            endpoint["path"],
            hashlib.sha256(canonical(body).encode()).hexdigest() if body is not None else None,
        )

    async def execute(self, key: str, params: dict[str, Any], idempotency_key: str) -> HttpOutcome:
        endpoint = self._endpoint(key)
        url, headers, query, body = self._render(endpoint, params)
        limits = self._limits(endpoint)
        header = endpoint.get("idempotency_header")
        auth_config = self.spec["auth"]
        inject = auth_config.get("inject", auth_config)
        if (
            header
            and inject.get("in", "header") == "header"
            and header.lower() == str(inject.get("name", "Authorization")).lower()
        ):
            raise ActionFailure("validation_failed")
        if header:
            if not 1 <= len(idempotency_key) <= 200 or any(
                ord(c) < 32 or ord(c) == 127 for c in idempotency_key
            ):
                raise ActionFailure("action_params_invalid")
            headers[header] = idempotency_key
        # Auth exchange precedes the mutation and may fail without dispatch.
        try:
            async with asyncio.timeout(limits.total_seconds):
                auth = await self.reader._auth(
                    headers, query, limits, force=False, authorize=self.authorize
                )
        except (HttpFailure, TimeoutError):
            return HttpOutcome("failed", "action_execution_failed")
        try:
            async with asyncio.timeout(limits.total_seconds):
                attempts = self.spec.get("retry", {}).get("max_attempts", 3)
                for i in range(attempts):
                    try:
                        await self.reader._rate_limit()
                        if self.authorize is not None:
                            await self.authorize()
                        result = await request_json(
                            self.policy,
                            endpoint["method"],
                            str(url.copy_merge_params(query)),
                            headers=headers,
                            body=body,
                            limits=limits,
                            auth_query=auth,
                            ca_pem=self.ca_pem,
                            authorize=self.authorize,
                        )
                    except HttpFailure as exc:
                        if exc.category in ("connect_failed", "dns_failed"):
                            if i + 1 < attempts:
                                await asyncio.sleep(min(1, 0.2 * 2**i))
                                continue
                            return HttpOutcome("failed", "action_execution_failed")
                        if exc.category == "egress_blocked":
                            return HttpOutcome("failed", "action_execution_failed")
                        # Read timeout, disconnect, malformed success response,
                        # oversized body: dispatch may already have changed the target.
                        return HttpOutcome("unknown", "action_outcome_unknown")
                    except TimeoutError:
                        return HttpOutcome("unknown", "action_outcome_unknown")
                    success = endpoint.get("success", {})
                    if result.status not in success.get("status", [200, 201, 202, 204]):
                        return HttpOutcome("failed", "action_execution_failed", result.status)
                    check = success.get("check")
                    if check is not None:
                        value = json_path(result.data, check["path"])
                        if not any(
                            type(value) is type(v) and value == v for v in check["ok_values"]
                        ):
                            return HttpOutcome("failed", "action_execution_failed", result.status)
                    return HttpOutcome("succeeded", "", result.status)
                return HttpOutcome("failed", "action_execution_failed")
        except TimeoutError:
            return HttpOutcome("unknown", "action_outcome_unknown")
