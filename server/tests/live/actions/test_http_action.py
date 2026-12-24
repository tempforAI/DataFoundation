from __future__ import annotations

import asyncio
import ipaddress
import json

import pytest

from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.http import transport
from datafoundation.connect.http.action import HttpAction


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("06:C-36")
@pytest.mark.asyncio
async def test_real_synthetic_http_action_confirmation_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[tuple[bytes, bytes]] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
            body = await reader.readexactly(length) if length else b""
            requests.append((head, body))
            if b"/slow " in head:
                # The mutation reached this synthetic target, then response is
                # withheld. Adapter must not retry.
                await asyncio.sleep(2)
                return
            response = b'{"ok":true}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(response)}\r\nConnection: close\r\n\r\n".encode()
                + response
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:

        async def pin(policy: EgressPolicy, host: str, requested: int) -> PinnedTarget:
            assert host == "fixture.test" and requested == port
            return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), requested)

        monkeypatch.setattr(transport, "pin_target", pin)
        spec = {
            "spec_version": 1,
            "base_url": f"http://fixture.test:{port}",
            "auth": {"type": "bearer", "secret": "token"},
            "write_endpoints": [
                {
                    "key": "send",
                    "name": "Send",
                    "method": "POST",
                    "path": "/send",
                    "body": {"v": "{{params.value}}"},
                    "idempotency_header": "Idempotency-Key",
                    "existence_check": {"path": "/exists", "expect_status": [200]},
                    "success": {"status": [200], "check": {"path": "$.ok", "ok_values": [True]}},
                },
                {
                    "key": "slow",
                    "name": "Slow",
                    "method": "POST",
                    "path": "/slow",
                    "timeout_ms": 1000,
                    "body": {"v": "{{params.value}}"},
                    "idempotency_header": "Idempotency-Key",
                },
            ],
        }
        action = HttpAction(spec, {"token": Secret("fixture-token")}, EgressPolicy("single"))
        params = {"value": "synthetic"}
        preview = await action.preview("send", params)
        assert preview.method == "POST" and preview.body_digest and len(requests) == 1
        assert requests[0][0].startswith(b"GET /exists")
        assert (await action.execute("send", params, "idem-1")).status == "succeeded"
        assert len(requests) == 2
        assert b"Idempotency-Key: idem-1".lower() in requests[1][0].lower()
        assert b"Bearer fixture-token" in requests[1][0]
        assert json.loads(requests[1][1]) == {"v": "synthetic"}
        result = await action.execute("slow", params, "idem-2")
        assert result.status == "unknown" and result.code == "action_outcome_unknown"
        assert len(requests) == 3
