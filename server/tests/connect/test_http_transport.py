from __future__ import annotations

import asyncio
import gzip
import ipaddress
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.http import transport
from datafoundation.connect.http.credentials import seal_slots, unseal_slots
from datafoundation.connect.http.transport import HttpFailure, Limits, request_json
from datafoundation.store.sealing import DecryptError
from tests.support.env import random_key
from tests.support.source_epoch import synthetic_ring


@pytest.mark.security
@pytest.mark.req("06:C-24")
@pytest.mark.asyncio
@pytest.mark.live
async def test_real_tcp_tls_pinned_host_and_compression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture.test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("fixture.test")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    (tmp_path / "cert.pem").write_bytes(pem)
    (tmp_path / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "cert.pem", tmp_path / "key.pem")
    sni: list[str | None] = []
    context.set_servername_callback(lambda sock, host, ctx: sni.append(host))
    captured: list[bytes] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            captured.append(request)
            body = b'{"ok":true}'
            extra = b""
            if b"/bomb " in request:
                body = gzip.compress(b'["' + b"x" * 200000 + b'"]')
                extra = b"Content-Encoding: gzip\r\n"
            elif b"/large " in request:
                body = b'["' + b"x" * 3000 + b'"]'
            elif b"/redirect " in request:
                writer.write(
                    b"HTTP/1.1 302 Found\r\nLocation: http://fixture.test/\r\n"
                    b"Content-Length: 0\r\n\r\n"
                )
                await writer.drain()
                return
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + extra
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context)
    port = server.sockets[0].getsockname()[1]
    policy = EgressPolicy("single")
    async with server:
        # The production policy denies loopback, even before a TCP attempt.
        with pytest.raises(HttpFailure, match="egress_blocked"):
            await request_json(policy, "GET", f"https://127.0.0.1:{port}", ca_pem=pem.decode())

        # Only this test's isolated synthetic server is substituted at the
        # pinning boundary; actual TCP/TLS/Host and response code are production.
        async def fixture_pin(p: EgressPolicy, host: str, requested: int) -> PinnedTarget:
            assert requested == port
            return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), requested)

        monkeypatch.setattr(transport, "pin_target", fixture_pin)
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        base = f"https://fixture.test:{port}"
        result = await request_json(policy, "GET", base, ca_pem=pem.decode())
        assert result.data == {"ok": True}
        assert sni == ["fixture.test"]
        assert f"host: fixture.test:{port}".encode() in captured[0].lower()
        with pytest.raises(HttpFailure):
            await request_json(policy, "GET", f"https://wrong.test:{port}", ca_pem=pem.decode())
        for suffix, max_bytes in (("/large", 1000), ("/bomb", 300000)):
            with pytest.raises(HttpFailure, match="http_response_too_large"):
                await request_json(
                    policy,
                    "GET",
                    base + suffix,
                    limits=Limits(max_bytes=max_bytes),
                    ca_pem=pem.decode(),
                )
        with pytest.raises(HttpFailure, match="protocol_error"):
            await request_json(
                policy, "GET", base + "/redirect", limits=Limits(redirects=1), ca_pem=pem.decode()
            )


@pytest.mark.security
@pytest.mark.req("06:C-50")
def test_url_reject_ambiguous_authority() -> None:
    for url in (
        "http://a@b/",
        "http://a\\b/",
        "http://a%2fb/",
        "file:///tmp/a",
        "http://a/#fragment",
        "http://a/\nnext",
        "http://a:65536/",
    ):
        with pytest.raises(HttpFailure):
            transport.checked_url(url)


@pytest.mark.security
@pytest.mark.req("06:C-48")
def test_http_credentials_bound_to_tenant_source_version() -> None:
    master = Secret(random_key())
    tenant, source = uuid4(), uuid4()
    encrypted = seal_slots(
        synthetic_ring(master), tenant, source, 1, {"token": Secret("not-a-real-token")}
    )
    assert (
        unseal_slots(synthetic_ring(master), tenant, source, 1, encrypted)["token"].reveal()
        == "not-a-real-token"
    )
    for t, s, v in ((uuid4(), source, 1), (tenant, uuid4(), 1), (tenant, source, 2)):
        with pytest.raises(DecryptError):
            unseal_slots(synthetic_ring(master), t, s, v, encrypted)
