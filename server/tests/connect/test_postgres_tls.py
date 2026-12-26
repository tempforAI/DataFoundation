"""Pure synthetic TLS boundary tests; real PG/native proof is separate."""

from __future__ import annotations

import asyncio
import ipaddress
import ssl
import sys
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import asyncpg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from datafoundation.connect import postgres_tls as m
from datafoundation.connect.egress import PinnedTarget
from datafoundation.connect.source import (
    Kind,
    PostgresConfig,
    SourceValidationError,
    parse_ca_certificates,
    parse_database_config,
)

HOST = "df-source.test.invalid"
IP = "8.8.8.8"
PORT = 5432
PIN = PinnedTarget(HOST, ipaddress.ip_address(IP), PORT)
CONFIG = PostgresConfig(host=HOST, database="synthetic", username="reader", sslmode="verify-full")


def ca_pem(*, ca: bool = True) -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic unit CA")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=0 if ca else None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def test_verify_full_context_only_and_explicit_ca_not_system_union() -> None:
    system = m.context_for(CONFIG, PIN)
    assert (
        system.check_hostname
        and system.verify_mode == ssl.CERT_REQUIRED
        and system.minimum_version == ssl.TLSVersion.TLSv1_2
    )
    private_config = CONFIG.model_copy(update={"sslrootcert_pem": ca_pem()})
    private = m.context_for(private_config, PIN)
    assert private.check_hostname and private.verify_mode == ssl.CERT_REQUIRED
    anchors = m.configured_anchors(private_config)
    assert anchors is not None and len(anchors) == 1
    # A managed runtime may preload ambient trust. The exact configured
    # anchor set, not SSLContext's union, is enforced after the handshake.
    assert anchors <= set(private.get_ca_certs(binary_form=True))
    for config, target in (
        (CONFIG.model_copy(update={"sslmode": "require"}), PIN),
        (CONFIG.model_copy(update={"sslmode": "prefer"}), PIN),
        (CONFIG.model_copy(update={"sslrootcert_pem": "invalid"}), PIN),
        (CONFIG, PinnedTarget("wrong.test.invalid", PIN.ip, PORT)),
    ):
        with pytest.raises(m.TLSUnavailable):
            m.context_for(config, target)


class TLSObject:
    def __init__(self, version: str = "TLSv1.3", certificate: dict[str, Any] | None = None) -> None:
        self._version = version
        self._certificate = certificate or {"subject": (("commonName", HOST),)}

    def version(self) -> str:
        return self._version

    def getpeercert(self) -> dict[str, Any]:
        return self._certificate


class Transport:
    def __init__(self, peer: tuple[str, int] = (IP, PORT), tls: TLSObject | None = None) -> None:
        self.peer, self.tls, self.closed = peer, tls, False

    def close(self) -> None:
        self.closed = True

    def get_extra_info(self, name: str) -> Any:
        return self.peer if name == "peername" else self.tls if name == "ssl_object" else None


class Loop:
    def __init__(self) -> None:
        self.base = Transport()
        self.secure = Transport(tls=TLSObject())
        self.calls: list[tuple[str, str, int] | tuple[str, str]] = []

    async def create_connection(self, protocol: Any, host: str, port: int) -> Any:
        self.calls.append(("connect", host, port))
        return self.base, object()

    async def start_tls(
        self, transport: Any, protocol: Any, context: ssl.SSLContext, *, server_hostname: str
    ) -> Any:
        self.calls.append(("tls", server_hostname))
        return self.secure


@pytest.mark.asyncio
async def test_numeric_transport_only_original_hostname_peer_and_tls_validation() -> None:
    context = m.context_for(CONFIG, PIN)
    loop = Loop()
    adapter = m.PinnedTLSLoop(cast(asyncio.AbstractEventLoop, loop), PIN, context)
    transport, protocol = await adapter.create_connection(lambda: None, IP, PORT)
    result = await adapter.start_tls(transport, protocol, context, server_hostname=IP)
    assert result is loop.secure and loop.calls == [("connect", IP, PORT), ("tls", HOST)]
    for host, port in ((HOST, PORT), (IP, PORT + 1), ("127.0.0.1", PORT)):
        with pytest.raises(m.TLSUnavailable):
            await adapter.create_connection(lambda: None, host, port)
    with pytest.raises(m.TLSUnavailable):
        await adapter.create_connection(lambda: None, IP, PORT, sock=object())
    with pytest.raises(m.TLSUnavailable):
        await adapter.create_unix_connection(lambda: None, "/synthetic/socket")
    with pytest.raises(AttributeError):
        _ = adapter.getaddrinfo
    loop.base = Transport(("1.1.1.1", PORT))
    with pytest.raises(m.TLSUnavailable):
        await adapter.create_connection(lambda: None, IP, PORT)
    assert loop.base.closed
    base = Transport()
    loop.secure = Transport(tls=TLSObject("TLSv1.1"))
    with pytest.raises(m.TLSUnavailable):
        await adapter.start_tls(base, object(), context, server_hostname=IP)
    assert loop.secure.closed
    with pytest.raises(m.TLSUnavailable):
        await adapter.start_tls(base, object(), context, server_hostname=HOST)
    assert base.closed


def test_actual_verified_chain_anchor_only_rejects_leaf_ambient_and_missing_chain() -> None:
    correct = m.configured_anchors(CONFIG.model_copy(update={"sslrootcert_pem": ca_pem()}))
    other = m.configured_anchors(CONFIG.model_copy(update={"sslrootcert_pem": ca_pem()}))
    assert correct is not None and other is not None
    root = next(iter(correct))
    wrong = next(iter(other))

    class Public:
        def __init__(self, chain: Any) -> None:
            self.chain = chain

        def get_verified_chain(self) -> Any:
            return self.chain

    m.verify_configured_anchor(Public([b"leaf", root]), correct)
    for chain in ([root], [b"leaf", wrong], [root, wrong], None):
        with pytest.raises(m.TLSUnavailable):
            m.verify_configured_anchor(Public(chain), correct)
    with pytest.raises(m.TLSUnavailable):
        m.verify_configured_anchor(object(), correct)

    class Certificate:
        def __init__(self, der: bytes) -> None:
            self.der = der

        def public_bytes(self, encoding: int) -> bytes:
            assert encoding == 2
            return self.der

    class Private:
        def get_verified_chain(self) -> list[Certificate]:
            return [Certificate(b"leaf"), Certificate(root)]

    class Wrapped:
        _sslobj = Private()

    m.verify_configured_anchor(Wrapped(), correct)
    with pytest.raises(m.TLSUnavailable):
        m.verify_configured_anchor(Wrapped(), other)
    m.verify_configured_anchor(object(), None)


def test_production_predicate_and_explicit_ca_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    pem = ca_pem()
    assert m.federated_tls_supported(CONFIG)
    assert m.federated_tls_supported(CONFIG.model_copy(update={"sslrootcert_pem": pem}))
    for bad in (
        CONFIG.model_copy(update={"sslmode": "disable"}),
        CONFIG.model_copy(update={"sslmode": "require"}),
        CONFIG.model_copy(update={"sslrootcert_pem": ""}),
        CONFIG.model_copy(update={"sslrootcert_pem": "x" * 65537}),
        CONFIG.model_copy(update={"sslrootcert_pem": pem * 65}),
        CONFIG.model_copy(update={"sslrootcert_pem": ca_pem(ca=False)}),
    ):
        assert not m.federated_tls_supported(bad)
    anchors = m.configured_anchors(CONFIG.model_copy(update={"sslrootcert_pem": pem}))

    class EmptyChain:
        def get_verified_chain(self) -> list[object]:
            return []

    class Wrapped:
        _sslobj = EmptyChain()

    with pytest.raises(m.TLSUnavailable):
        m.verify_configured_anchor(Wrapped(), anchors)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "version_info", (3, 13, 0))
        with pytest.raises(m.TLSUnavailable):
            m.verify_configured_anchor(Wrapped(), anchors)


@pytest.mark.asyncio
async def test_pinned_tls_upgrade_no_transport_or_wrong_anchor() -> None:
    context = m.context_for(CONFIG, PIN)
    loop = Loop()
    adapter = m.PinnedTLSLoop(cast(asyncio.AbstractEventLoop, loop), PIN, context)
    base = Transport()
    loop.secure = None  # type: ignore[assignment]
    with pytest.raises(m.TLSUnavailable):
        await adapter.start_tls(base, object(), context, server_hostname=IP)
    assert base.closed
    loop.secure = Transport()
    with pytest.raises(m.TLSUnavailable):
        await adapter.start_tls(Transport(), object(), context, server_hostname=IP)
    assert loop.secure.closed
    loop.secure = Transport(tls=TLSObject())
    anchored = m.PinnedTLSLoop(
        cast(asyncio.AbstractEventLoop, loop), PIN, context, frozenset({b"configured root"})
    )
    with pytest.raises(m.TLSUnavailable):
        await anchored.start_tls(Transport(), object(), context, server_hostname=IP)
    assert loop.secure.closed

    class DelegatedLoop(Loop):
        def time(self) -> float:
            return 42.0

    delegated = m.PinnedTLSLoop(cast(asyncio.AbstractEventLoop, DelegatedLoop()), PIN, context)
    assert delegated.time() == 42.0


@pytest.mark.asyncio
async def test_exact_asyncpg_connect_boundary_and_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datafoundation.config import Secret

    receipt = object()
    state = "ok"

    async def connect(**kwargs: Any) -> Any:
        assert kwargs["host"] == IP and kwargs["port"] == PORT and kwargs["direct_tls"] is False
        assert isinstance(kwargs["loop"], m.PinnedTLSLoop) and kwargs["ssl"].check_hostname
        assert kwargs["server_settings"] == {"test": "synthetic"}
        if state == "error":
            raise RuntimeError("private marker")
        if state == "cancel":
            raise asyncio.CancelledError()
        return receipt

    monkeypatch.setattr(asyncpg, "connect", connect)

    async def call() -> Any:
        return await m.connect_verify_full(
            CONFIG,
            PIN,
            Secret("synthetic"),
            statement_timeout=5,
            server_settings={"test": "synthetic"},
        )

    assert await call() is receipt
    state = "error"
    with pytest.raises(m.TLSUnavailable, match="tls_failed"):
        await call()
    state = "cancel"
    with pytest.raises(asyncio.CancelledError):
        await call()
    monkeypatch.setattr(asyncpg, "__version__", "0.0")
    with pytest.raises(m.TLSUnavailable):
        await call()


def test_pure_certificate_config_rejects_other_pem_and_legacy_mixed_data() -> None:
    ca = ca_pem()
    key = (
        ec.generate_private_key(ec.SECP256R1())
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode("ascii")
    )
    # Actual cryptography multi-cert helper ignores non-certificate blocks.
    assert len(x509.load_pem_x509_certificates((ca + key).encode("ascii"))) == 1
    assert len(parse_ca_certificates(" \n" + ca + "\r\n" + ca_pem())) == 2
    for raw in (ca + key, key + ca, ca + "untrusted trailing data", ca + "\x00"):
        with pytest.raises(SourceValidationError, match="validation_failed"):
            parse_ca_certificates(raw)
        # Every configurable database CA field uses the same non-secret boundary.
        cases: tuple[tuple[Kind, str], ...] = (
            ("postgresql", "sslrootcert_pem"),
            ("mysql", "ssl_ca_pem"),
            ("sqlserver", "ca_pem"),
        )
        for kind, slot in cases:
            with pytest.raises(SourceValidationError, match="validation_failed"):
                parse_database_config(
                    kind,
                    "single",
                    {"host": HOST, "database": "synthetic", "username": "reader", slot: raw},
                )
        with pytest.raises(m.TLSUnavailable, match="tls_failed"):
            m.configured_anchors(CONFIG.model_copy(update={"sslrootcert_pem": raw}))
