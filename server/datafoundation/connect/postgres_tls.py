"""Pinned verify-full asyncpg TLS transport.

No global DNS monkeypatch and no user-supplied network paths. The exact
asyncpg ABI's normal PostgreSQL STARTTLS uses the provided loop to create a
numeric-IP transport, then upgrade it with the trusted hostname. Real driver
and native scanner capability probes are required before enabling this path.
"""

from __future__ import annotations

import _ssl
import asyncio
import ipaddress
import ssl
import sys
from typing import Any

import asyncpg
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from datafoundation.config import Secret
from datafoundation.connect.egress import PinnedTarget, canonical
from datafoundation.connect.source import PostgresConfig, normalize_host, parse_ca_certificates


class TLSUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("tls_failed")


def federated_tls_supported(config: PostgresConfig) -> bool:
    """The product gate is explicit verify-full only; plaintext is test DI."""
    if config.sslmode != "verify-full":
        return False
    try:
        configured_anchors(config)
        return True
    except TLSUnavailable:
        return False


def configured_anchors(config: PostgresConfig) -> frozenset[bytes] | None:
    if config.sslrootcert_pem is None:
        return None
    try:
        certs = parse_ca_certificates(config.sslrootcert_pem)
        for cert in certs:
            if not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
                raise TLSUnavailable()
        return frozenset(cert.public_bytes(Encoding.DER) for cert in certs)
    except Exception:
        raise TLSUnavailable() from None


def verify_configured_anchor(ssl_object: Any, anchors: frozenset[bytes] | None) -> None:
    if anchors is None:
        return
    try:
        public = getattr(ssl_object, "get_verified_chain", None)
        if callable(public):
            chain = public()
            if not isinstance(chain, list) or not 2 <= len(chain) <= 64:
                raise TLSUnavailable()
            root = chain[-1]
        else:
            # Exact project Python 3.12 has this verified-chain interface on
            # the underlying SSL object, not on SSLObject's public surface.
            # Never use the unverified chain or a leaf certificate as anchor.
            if sys.version_info[:2] != (3, 12):
                raise TLSUnavailable()
            private = getattr(getattr(ssl_object, "_sslobj", None), "get_verified_chain", None)
            if not callable(private):
                raise TLSUnavailable()
            chain = private()
            if not isinstance(chain, list) or not 2 <= len(chain) <= 64:
                raise TLSUnavailable()
            root = chain[-1].public_bytes(_ssl.ENCODING_DER)
        if type(root) is not bytes or root not in anchors:
            raise TLSUnavailable()
    except Exception:
        raise TLSUnavailable() from None


def context_for(config: PostgresConfig, target: PinnedTarget) -> ssl.SSLContext:
    """Only explicit full host/chain validation; no downgrade or fallback."""
    try:
        if (
            config.sslmode != "verify-full"
            or normalize_host(config.host) != target.host
            or config.port != target.port
        ):
            raise TLSUnavailable()
        if config.sslrootcert_pem is None:
            context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        else:
            # Managed runtimes may have ambient trust even in a fresh context.
            # Enforce the actual verified anchor before asyncpg startup below.
            configured_anchors(config)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cadata=config.sslrootcert_pem)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.verify_mode = ssl.CERT_REQUIRED
        context.check_hostname = True
        return context
    except Exception:
        raise TLSUnavailable() from None


class PinnedTLSLoop:
    """Scoped adapter for asyncpg's explicit loop argument, not global state."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        target: PinnedTarget,
        context: ssl.SSLContext,
        anchors: frozenset[bytes] | None = None,
    ) -> None:
        self._loop, self._target, self._context = loop, target, context
        self._anchors = anchors

    _DELEGATED = frozenset(
        {
            "call_exception_handler",
            "call_later",
            "call_soon",
            "call_soon_threadsafe",
            "create_future",
            "create_task",
            "get_debug",
            "get_exception_handler",
            "is_closed",
            "run_in_executor",
            "time",
        }
    )

    def __getattr__(self, name: str) -> Any:
        # No alternate resolver/socket/connection method can escape this pin.
        # The exact locked asyncpg version uses these non-network loop helpers.
        if name not in self._DELEGATED:
            raise AttributeError(name)
        return getattr(self._loop, name)

    def _peer(self, transport: Any) -> None:
        try:
            peer = transport.get_extra_info("peername")
            if (
                not isinstance(peer, tuple)
                or len(peer) < 2
                or canonical(ipaddress.ip_address(peer[0])) != canonical(self._target.ip)
                or peer[1] != self._target.port
            ):
                raise TLSUnavailable()
        except Exception:
            transport.close()
            raise TLSUnavailable() from None

    async def create_connection(
        self,
        protocol_factory: Any,
        host: str | None = None,
        port: int | None = None,
        **kwargs: Any,
    ) -> Any:
        # Exact locked driver's normal STARTTLS passes the numeric target and
        # no SSL/socket override. Other paths fail rather than re-resolve DNS.
        if host != str(self._target.ip) or port != self._target.port or kwargs:
            raise TLSUnavailable()
        transport, protocol = await self._loop.create_connection(
            protocol_factory, str(self._target.ip), self._target.port
        )
        self._peer(transport)
        return transport, protocol

    async def create_unix_connection(self, *args: Any, **kwargs: Any) -> Any:
        raise TLSUnavailable()

    async def start_tls(
        self,
        transport: Any,
        protocol: Any,
        sslcontext: ssl.SSLContext,
        *,
        server_hostname: str | None = None,
        **kwargs: Any,
    ) -> Any:
        if (
            sslcontext is not self._context
            or server_hostname != str(self._target.ip)
            or kwargs
            or not sslcontext.check_hostname
            or sslcontext.verify_mode != ssl.CERT_REQUIRED
        ):
            transport.close()
            raise TLSUnavailable()
        self._peer(transport)
        secured = await self._loop.start_tls(
            transport, protocol, sslcontext, server_hostname=self._target.host
        )
        if secured is None:
            transport.close()
            raise TLSUnavailable()
        self._peer(secured)
        ssl_object = secured.get_extra_info("ssl_object")
        if (
            ssl_object is None
            or ssl_object.version() not in {"TLSv1.2", "TLSv1.3"}
            or not ssl_object.getpeercert()
        ):
            secured.close()
            raise TLSUnavailable()
        try:
            verify_configured_anchor(ssl_object, self._anchors)
        except TLSUnavailable:
            secured.close()
            raise
        return secured


async def connect_verify_full(
    config: PostgresConfig,
    target: PinnedTarget,
    password: Secret,
    *,
    statement_timeout: int,
    server_settings: dict[str, str],
) -> Any:
    if asyncpg.__version__ != "0.32.0":
        raise TLSUnavailable()
    context = context_for(config, target)
    loop = PinnedTLSLoop(asyncio.get_running_loop(), target, context, configured_anchors(config))
    try:
        return await asyncpg.connect(
            host=str(target.ip),
            port=target.port,
            database=config.database,
            user=config.username,
            password=password.reveal(),
            ssl=context,
            direct_tls=False,
            loop=loop,
            timeout=config.connect_timeout_seconds,
            command_timeout=statement_timeout,
            server_settings=server_settings,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        raise TLSUnavailable() from None
