"""Real bounded draft connector trial, no source credentials or records in output."""

from __future__ import annotations

import asyncio
import ipaddress
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from datafoundation.ai.connect_api import extract_api, trial_read
from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.http import transport


@pytest.mark.live
@pytest.mark.req("10:10-17")
@pytest.mark.asyncio
async def test_two_page_actual_connector_trial(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[bytes] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            requests.append(header)
            path = header.split(b" ")[1].decode()
            page = int(parse_qs(urlsplit(path).query).get("page", ["1"])[0])
            payload = json.dumps(
                {
                    "items": [
                        {
                            "id": i + page * 10,
                            "name": "synthetic confidential row",
                            "newField": True,
                        }
                        for i in range(10)
                    ],
                    "totalPages": 2,
                }
            ).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                + f"Content-Length: {len(payload)}\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def pin(policy: EgressPolicy, host: str, requested: int) -> PinnedTarget:
        assert host == "fixture.test" and requested == port
        return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), requested)

    monkeypatch.setattr(transport, "pin_target", pin)
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {"type": "object", "properties": {"id": {"type": "integer"}}},
            },
            "totalPages": {"type": "integer"},
        },
    }
    operation = {
        "parameters": [
            {"in": "query", "name": "page", "schema": {"type": "integer"}},
            {"in": "query", "name": "size", "schema": {"type": "integer"}},
        ],
        "responses": {"200": {"content": {"application/json": {"schema": schema}}}},
    }
    doc = {"openapi": "3.0.0", "paths": {"/items": {"get": operation}}}
    draft = extract_api(json.dumps(doc), f"http://fixture.test:{port}", auth_type="bearer")
    ep = draft.spec["read_endpoints"][0]
    async with server:
        result = await trial_read(
            draft.spec, ep["key"], {"token": Secret("fixture-token")}, EgressPolicy("single"), {}
        )
        assert result.ok, result.code
        assert len(requests) == 2
        assert b"page=1" in requests[0] and b"page=2" in requests[1]
        assert all(b"size=10" in r and b"Bearer fixture-token" in r for r in requests)
        assert {f["name"] for f in result.sample_fields} == {"id", "name", "new_field"}
        assert "synthetic confidential row" not in repr(result) and "fixture-token" not in repr(
            result
        )
