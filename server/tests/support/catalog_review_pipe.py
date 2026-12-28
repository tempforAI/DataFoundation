"""One fixed C21 React-to-ASGI synthetic review flow over anonymous pipes.

Run only as `python -m tests.support.catalog_review_pipe` in the dedicated CI.
This fixture accepts five predefined requests, not arbitrary HTTP forwarding.
The existing registered handlers and normal synthetic session/CSRF guard run.
No product code, database, model, listening socket, or real credential is used.
"""

from __future__ import annotations

import base64
import hashlib
import json
import signal
import socket
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any, NoReturn, cast
from uuid import UUID

import httpx
import pytest

from datafoundation.ai import catalog_routes as routes
from datafoundation.ai.catalog_service import CatalogService
from datafoundation.api import routes as page_routes
from datafoundation.api.routes import CookieNames
from datafoundation.connect.repository import SourceConflict
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal
from tests.ai.test_catalog_review_http import (
    CSRF,
    DATASET,
    FIRST,
    OTHER,
    OTHER_DATASET,
    SECOND,
    SESSION,
    THIRD,
    MemoryCatalog,
    P,
)
from tests.support.apptest import Client, make_app

MAX_FRAME_BYTES = 8192
MAX_RESPONSE_BYTES = 16384
DEADLINE_SECONDS = 30
GET_PATH = f"/api/v1/catalog/suggestions?dataset_id={DATASET}&status=pending&limit=50"
POST_PATH = "/api/v1/catalog/suggestions/decide"
IDS = (FIRST, SECOND, THIRD)
FRAME_KEYS = frozenset({"seq", "method", "path", "credentials", "headers", "body_b64"})


class ContractError(RuntimeError):
    """The dedicated five-step fixture received a non-contract operation."""


def _require(condition: bool) -> None:
    if not condition:
        raise ContractError("C21 fixed synthetic contract mismatch")


def _timeout(_signum: int, _frame: FrameType | None) -> NoReturn:
    raise ContractError("C21 fixed synthetic contract deadline")


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        _require(key not in result)
        result[key] = value
    return result


def _not_constant(_value: str) -> NoReturn:
    raise ContractError("C21 fixed synthetic JSON constant")


def _json_body(ids: tuple[UUID, ...]) -> bytes:
    return json.dumps(
        {"decisions": [{"id": str(id), "op": "accept"} for id in ids]},
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")


def _read_frame(seq: int) -> tuple[dict[str, str], bytes]:
    line = sys.stdin.buffer.readline(MAX_FRAME_BYTES + 1)
    _require(0 < len(line) <= MAX_FRAME_BYTES and line.endswith(b"\n"))
    _require(all(byte < 128 for byte in line) and b"\r" not in line)
    frame = json.loads(line, object_pairs_hook=_object, parse_constant=_not_constant)
    _require(isinstance(frame, dict) and frozenset(frame) == FRAME_KEYS)
    _require(type(frame["seq"]) is int and frame["seq"] == seq)
    post = seq in (2, 4)
    _require(frame["method"] == ("POST" if post else "GET"))
    _require(frame["path"] == (POST_PATH if post else GET_PATH))
    _require(frame["credentials"] == "same-origin")
    expected_headers = {"accept": "application/json"}
    if post:
        expected_headers |= {"content-type": "application/json", "x-csrf-token": CSRF}
    _require(frame["headers"] == expected_headers)
    headers = cast(dict[str, str], frame["headers"])
    if not post:
        _require(frame["body_b64"] is None)
        return headers, b""
    encoded = frame["body_b64"]
    _require(isinstance(encoded, str) and len(encoded) <= 2048)
    body = base64.b64decode(encoded, validate=True)
    _require(base64.b64encode(body).decode("ascii") == encoded)
    _require(body == _json_body(IDS if seq == 2 else (THIRD,)))
    return headers, body


def _blocked(*_args: Any, **_kwargs: Any) -> NoReturn:
    raise ContractError("C21 fixture forbids external network")


def _block_network(patch: pytest.MonkeyPatch) -> None:
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def guarded_connect(sock: socket.socket, address: Any) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            _blocked()
        connect(sock, address)

    def guarded_connect_ex(sock: socket.socket, address: Any) -> int:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            _blocked()
        return connect_ex(sock, address)

    patch.setattr(socket.socket, "bind", _blocked)
    patch.setattr(socket.socket, "listen", _blocked)
    patch.setattr(socket.socket, "connect", guarded_connect)
    patch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    for name in (
        "create_connection",
        "getaddrinfo",
        "gethostbyname",
        "gethostbyname_ex",
    ):
        patch.setattr(socket, name, _blocked)


@contextmanager
def _fixture() -> Iterator[tuple[Client, MemoryCatalog, dict[str, str]]]:
    with pytest.MonkeyPatch.context() as patch:
        _block_network(patch)
        app = make_app(routers=[routes.router])
        memory = MemoryCatalog()
        del memory.rows[OTHER]
        del memory.metadata[(OTHER_DATASET, "label")]
        memory.fail_once[THIRD] = SourceConflict("version_conflict")
        database = app.state.db
        names = cast(CookieNames, app.state.cookie_names)

        async def session(db: Database, token: str) -> Principal:
            _require(db is database and token == SESSION)
            return P

        def service(db: Database) -> CatalogService:
            _require(db is database)
            return cast(CatalogService, memory)

        patch.setattr(page_routes, "resolve_session", session)
        patch.setattr(routes, "CatalogService", service)
        http = Client(app)
        try:
            yield http, memory, {names.session: SESSION, names.csrf: CSRF}
        finally:
            http.close()


def _check_response(seq: int, response: httpx.Response) -> None:
    _require(response.status_code == 200)
    _require(response.headers.get("content-type") == "application/json")
    _require(len(response.content) <= MAX_RESPONSE_BYTES)
    payload = response.json()
    if seq == 2:
        _require(
            payload
            == {
                "applied": [str(FIRST), str(SECOND)],
                "failed": [{"id": str(THIRD), "code": "version_conflict"}],
            }
        )
    elif seq == 4:
        _require(payload == {"applied": [str(THIRD)], "failed": []})
    else:
        pending = IDS if seq == 1 else (THIRD,) if seq == 3 else ()
        _require(isinstance(payload, dict) and frozenset(payload) == {"items", "total"})
        _require(payload["total"] == len(pending))
        _require([row["id"] for row in payload["items"]] == [str(id) for id in pending])
        _require(
            all(
                row["dataset"]["id"] == str(DATASET) and row["status"] == "pending"
                for row in payload["items"]
            )
        )


def _check_complete(memory: MemoryCatalog) -> None:
    _require(set(memory.rows) == set(IDS))
    _require(memory.list_calls == [(DATASET, "pending", 50, 0)] * 3)
    _require(
        memory.decisions
        == [
            (FIRST, True, None),
            (SECOND, True, None),
            (THIRD, True, None),
            (THIRD, True, None),
        ]
    )
    _require(all(memory.rows[id]["status"] == "accepted" for id in IDS))
    _require(memory.fail_once == {})
    _require(
        memory.metadata
        == {
            (DATASET, "label"): "设备",
            (DATASET, "description"): "设备档案说明",
            (DATASET, "row_meaning"): "每行代表一台设备",
        }
    )


def _write_frame(seq: int, response: httpx.Response) -> None:
    frame = {
        "seq": seq,
        "status": response.status_code,
        "content_type": response.headers["content-type"],
        "body_b64": base64.b64encode(response.content).decode("ascii"),
        "request_sha256": hashlib.sha256(response.request.content).hexdigest(),
        "response_sha256": hashlib.sha256(response.content).hexdigest(),
    }
    encoded = json.dumps(frame, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    _require(len(encoded) + 1 <= MAX_FRAME_BYTES)
    sys.stdout.buffer.write(encoded + b"\n")
    sys.stdout.buffer.flush()


def main() -> int:
    signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(DEADLINE_SECONDS)
    try:
        _require(len(sys.argv) == 1)
        with _fixture() as (http, memory, cookies):
            for seq in range(1, 6):
                headers, body = _read_frame(seq)
                post = seq in (2, 4)
                # The address is a constant selected by the fixed step, never frame input.
                response = http.request(
                    "POST" if post else "GET",
                    POST_PATH if post else GET_PATH,
                    cookies=cookies,
                    headers=headers,
                    content=body,
                )
                _require(response.request.content == body)
                _check_response(seq, response)
                if seq == 5:
                    _check_complete(memory)
                _write_frame(seq, response)
        return 0
    except Exception:
        # No input frames, cookie values, arbitrary exceptions, or data go to diagnostics.
        sys.stderr.write("C21 fixed synthetic review flow failed.\n")
        return 1
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    raise SystemExit(main())
