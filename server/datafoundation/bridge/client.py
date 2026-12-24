"""Origin-bound async HTTP transport for the public ZenS extension API."""

from __future__ import annotations

import json
import ssl
import time
from collections.abc import Callable, Mapping
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from datafoundation.bridge.paths import Endpoint
from datafoundation.clock import SYSTEM_CLOCK


def _wall_time() -> float:
    return SYSTEM_CLOCK.now().timestamp()


class BridgeError(Exception):
    """Sanitized failure; no response body, URL, or credentials."""

    def __init__(
        self, code: str, status: int | None = None, retry_after: float | None = None
    ) -> None:
        self.code = code
        self.status = status
        self.retry_after = retry_after
        super().__init__(code)


def _unique_pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise BridgeError("invalid_response")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise BridgeError("invalid_response")


_ENDPOINT_AUTH = {
    Endpoint.JWKS: ("GET", "public"),
    Endpoint.PAIR: ("POST", "public"),
    Endpoint.OAUTH_EXCHANGE: ("POST", "basic"),
    Endpoint.INSTALLATIONS: ("GET", "basic"),
    Endpoint.MANIFEST: ("PUT", "basic"),
    Endpoint.ROTATE_CREDENTIAL: ("POST", "basic"),
    Endpoint.USERINFO: ("GET", "bearer"),
    Endpoint.ORG_SNAPSHOT: ("GET", "bearer"),
    Endpoint.ORG_VERSION: ("GET", "bearer"),
    Endpoint.RECORD_CHANGES: ("GET", "bearer"),
    Endpoint.AUTHZ_VISIBLE: ("POST", "bearer"),
}


class ZensClient:
    """One origin and caller installation; no redirects, environmental proxies, or auto-retries."""

    def __init__(
        self,
        origin: str,
        *,
        tls: ssl.SSLContext | bool = True,
        allow_http: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = _wall_time,
    ) -> None:
        url = httpx.URL(origin)
        if (
            url.scheme not in ({"https", "http"} if allow_http else {"https"})
            or not url.host
            or url.userinfo
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
            or tls is False
            or (
                isinstance(tls, ssl.SSLContext)
                and (tls.verify_mode != ssl.CERT_REQUIRED or not tls.check_hostname)
            )
        ):
            raise ValueError("invalid main-program origin or TLS policy")
        self._http = httpx.AsyncClient(
            base_url=url,
            verify=tls,
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(5.0),
            transport=transport,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        )
        self._retry_until: dict[Endpoint, float] = {}
        self._now = monotonic
        self._wall = wall_clock
        self._disabled = False
        self._next_probe = 0.0

    def ensure_available(self) -> None:
        """Consult before serving cached tokens or returning locally-derived tool data."""
        if self._disabled:
            raise BridgeError("extension_disabled", 403)

    def mark_recovered(self) -> None:
        """Only after a separately verified fresh service-account token."""
        self._disabled = False

    def _delay(self, header: str) -> float:
        if header.isascii() and header.isdecimal() and len(header) < 10:
            return float(int(header))
        try:
            when = parsedate_to_datetime(header)
            if when.tzinfo is not None:
                return max(0.0, when.timestamp() - self._wall())
        except (ValueError, TypeError, OverflowError):
            pass
        return 60.0

    async def aclose(self) -> None:
        await self._http.aclose()

    async def jwks(self) -> dict[str, Any]:
        return await self.request(Endpoint.JWKS)

    async def request(
        self,
        endpoint: Endpoint,
        *,
        basic: tuple[str, str] | None = None,
        bearer: str | None = None,
        data: Mapping[str, str] | None = None,
        body: dict[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        recovery_probe: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(endpoint, Endpoint):
            raise BridgeError("invalid_endpoint")
        method, auth_kind = _ENDPOINT_AUTH[endpoint]
        if (auth_kind == "basic") != (basic is not None) or (auth_kind == "bearer") != (
            bearer is not None
        ):
            raise BridgeError("invalid_credentials")
        if data is not None and body is not None:
            raise BridgeError("invalid_request")
        if self._now() < self._retry_until.get(endpoint, 0):
            raise BridgeError("retry_later", 429)
        if recovery_probe:
            if (
                endpoint is not Endpoint.OAUTH_EXCHANGE
                or body is None
                or body.get("grant_type") != "client_credentials"
            ):
                raise BridgeError("invalid_recovery_probe")
            if not self._disabled or self._now() < self._next_probe:
                raise BridgeError("retry_later", 403)
            self._next_probe = self._now() + 300
        elif endpoint not in {Endpoint.JWKS, Endpoint.PAIR}:
            self.ensure_available()
        headers = {"Authorization": "Bearer " + bearer} if bearer is not None else {}
        try:
            async with self._http.stream(
                method,
                endpoint.value,
                auth=basic,
                headers=headers,
                data=data,
                json=body,
                params=params,
            ) as response:
                # RFC Retry-After delta-seconds; default 60 if malformed or unavailable.
                if response.status_code == 429:
                    raw = response.headers.get("Retry-After", "")
                    delay = self._delay(raw)
                    self._retry_until[endpoint] = self._now() + delay
                    raise BridgeError("retry_later", 429, delay)
                is_error = not 200 <= response.status_code < 300
                pair_error_status = endpoint is Endpoint.PAIR and response.status_code in (
                    401,
                    409,
                    422,
                )
                if is_error and response.status_code != 403 and not pair_error_status:
                    raise BridgeError("remote_failure", response.status_code)
                mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise BridgeError("invalid_response")
                if mime != "application/json":
                    raise BridgeError("invalid_response")
                raw_body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(raw_body) + len(chunk) > 1024 * 1024:
                        raise BridgeError("response_too_large")
                    raw_body.extend(chunk)
                decoded = json.loads(
                    raw_body.decode("utf-8"),
                    object_pairs_hook=_unique_pairs,
                    parse_constant=_reject_constant,
                )
                if not isinstance(decoded, dict):
                    raise BridgeError("invalid_response")
                if is_error:
                    error = decoded.get("error")
                    code = error.get("code") if isinstance(error, dict) else None
                    if pair_error_status and code in (
                        "pairing_code_invalid",
                        "secret_key_not_configured",
                        "extension_key_taken",
                        "manifest_invalid",
                        "scope_not_allowed",
                        "protocol_incompatible",
                        "callback_unreachable",
                    ):
                        raise BridgeError(str(code), response.status_code)
                    if code == "extension_disabled":
                        # Before an authorization code is exchanged, the tenant is not known.
                        # One denied login must not pause the deployment-wide bootstrap client.
                        if bearer is not None or (
                            endpoint is Endpoint.OAUTH_EXCHANGE
                            and body is not None
                            and body.get("grant_type") == "client_credentials"
                        ):
                            self._disabled = True
                            self._next_probe = self._now() + 300
                        raise BridgeError("extension_disabled", 403)
                    raise BridgeError("remote_failure", response.status_code)
                return decoded
        except httpx.HTTPError as exc:
            cause: BaseException | None = exc
            while cause is not None:
                if isinstance(cause, ssl.SSLError):
                    raise BridgeError("tls_failure") from None
                cause = cause.__cause__
            raise BridgeError("transport_failure") from None
        except (UnicodeError, ValueError, RecursionError):
            raise BridgeError("transport_failure") from None
