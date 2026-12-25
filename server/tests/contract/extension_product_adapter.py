"""Public contract runner adapter for actual DF components.

Test-only: ASGI invokes real protocol routes, HTTP peer is synthetic, crypto is
real. No production DB, no credentials on disk, no use of reference verdicts.
Unimplemented product paths are explicitly uncovered.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI

from datafoundation.actions.callbacks import ActionCallbacks
from datafoundation.actions.params import ActionFailure
from datafoundation.actions.runs import Actions
from datafoundation.api.errors import install_error_handlers
from datafoundation.api.middleware import RequestContextMiddleware
from datafoundation.bridge import protocol_health
from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.manifest import SCOPES, manifest
from datafoundation.bridge.master_sync_sender import MasterRecordClient
from datafoundation.bridge.org_snapshot import SnapshotError, parse_pages
from datafoundation.bridge.pairing import (
    PairingError,
    pair_once,
    parse_installations,
    parse_pair_result,
    sync_manifest,
)
from datafoundation.bridge.pairing_admin import PairAdminError, rotate_pairing_secret
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.protocol import ProtocolContext, create_protocol_router
from datafoundation.bridge.runtime import BridgeRuntime, _TenantClient
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.bridge.sso import SsoFlow
from datafoundation.bridge.sso_routes import create_sso_router
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier, Unauthorized
from datafoundation.bridge.tools.result import Output
from datafoundation.bridge.tools.service import Caller, Tools
from datafoundation.bridge.visible import VisibleError, check_visible, list_visible
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect.master_sync.execution import UpstreamError, parse_outcomes
from datafoundation.logs import context_value
from datafoundation.store import Database
from datafoundation.store.sealing import platform_aad, seal
from datafoundation.tenancy.provision import Installation
from tests.actions.test_callbacks import Memory, state
from tests.bridge.test_bridge_edges import paired_rows
from tests.bridge.test_jwks_manifest_store import ReplicaDb
from tests.bridge.test_pairing_admin import AdminDb
from tests.bridge.test_pairing_runtime import paired_fixture
from tests.bridge.test_sso_flow import Setup, b64
from tests.bridge.test_tools_changed import LocalCatalogue
from tests.bridge.tools.test_tool_contract import Harness
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env

M = importlib.import_module("matcher")  # public runner supplies the module path

ROOT = Path(__file__).resolve().parents[3] / "contract-tests"


def _fixture(rel: str, values: dict[str, Any] | None = None) -> Any:
    return M.to_plain(M.instantiate(M.load_file(str(ROOT / rel)), values or {}, salt=rel))


def _accepted() -> dict[str, bool]:
    return {"accepted": True}


def _rejected(code: str) -> dict[str, Any]:
    return {"accepted": False, "code": code}


def _message(response: httpx.Response) -> dict[str, Any]:
    return {
        "status": response.status_code,
        "headers": dict(response.headers),
        "body": response.json(),
    }


async def _protocol(
    body: Any = None,
    *,
    health: bool = False,
    invalid_token: bool = False,
    version: str = "1.0",
    tools: Tools | None = None,
    wire_headers: dict[str, str] | None = None,
    readiness_failure: str | None = None,
) -> httpx.Response:
    setup = Setup()
    seen: set[str] = set()

    async def current() -> bool:
        return True

    async def replay(tid: str, jti: str, purpose: str, exp: int) -> bool:
        if jti in seen:
            return False
        seen.add(jti)
        return True

    app = FastAPI()
    app.state.clock = SYSTEM_CLOCK
    app.state.readiness = StaticReadiness(
        dict.fromkeys(("database", "migrations", "master_key", "data_dirs", "extensions"), "ok")
        | ({"database": readiness_failure} if readiness_failure is not None else {})
    )
    install_error_handlers(app)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(protocol_health.router)
    app.include_router(
        create_protocol_router(
            ProtocolContext(
                setup.verify,
                setup.installed,
                replay,
                current,
                tools=tools,
            )
        )
    )
    token = setup.sign(
        "zens-call+jwt",
        setup.base(120)
        | {
            "aud": [setup.client_id],
            "cid": setup.client_id,
            "pur": "catalog",
            "sub": setup.account,
        },
    )
    if isinstance(body, dict) and body.get("method") == "tools/call":
        token = setup.sign(
            "zens-user+jwt",
            setup.base(120)
            | {
                "aud": ["zens-api", setup.client_id],
                "cid": setup.client_id,
                "pur": "tool",
                "tcl": body.get("params", {}).get("name"),
                "scope": "records.read",
                "trn": str(uuid4()),
            },
        )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:
            if health:
                return await client.get("/zens/v1/health")
            return await client.post(
                "/zens/v1/mcp",
                json=body,
                headers=(
                    {"ZenS-Protocol-Version": version}
                    | (wire_headers or {})
                    | {"Authorization": "Bearer " + ("invalid" if invalid_token else token)}
                ),
            )
    finally:
        await setup.client.aclose()


def _rpc_request(method: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": "zens-" + str(uuid4()), "method": method, "params": params}


async def _service_request() -> dict[str, Any]:
    setup = Setup()
    try:
        cache = ServiceTokenCache(
            setup.client,
            setup.verify,
            (setup.client_id, "synthetic"),
            tenant_id=setup.tenant,
            installation_id=setup.install,
            account_id=setup.account,
            now=lambda: setup.now.timestamp(),
        )
        await cache.get()
        requests = [r for r in setup.requests if r.url.path == Endpoint.OAUTH_EXCHANGE.value]
        assert len(requests) == 1
        return {"body": json.loads(requests[0].content), "headers": dict(requests[0].headers)}
    finally:
        await setup.client.aclose()


async def _visible(body: dict[str, Any], producing: bool, mode: str) -> dict[str, Any]:
    captured: list[httpx.Request] = []
    sample_user = uuid4()
    ids = [uuid4(), uuid4(), uuid4()]
    if producing:
        if mode == "check":
            peer = {"mode": "check", "authz_version": 1, "visible": [str(ids[0])]}
        else:
            peer = {
                "mode": "list",
                "object": "sample_item",
                "match": "record_id",
                "authz_version": 1,
                "unrestricted": True,
                "hidden_properties": [],
                "items": [],
                "next_cursor": None,
            }
    else:
        peer = body
        if mode == "check":
            ids = [UUID(x) for x in body["visible"]] + [uuid4()]

    def respond(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if len(captured) == 1:
            return httpx.Response(200, json=peer)
        return httpx.Response(200, json=peer | {"items": [], "next_cursor": None})

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(respond))
    try:
        if mode == "check":
            await check_visible(
                client, "synthetic", "sample_item", ids, service=True, user=sample_user
            )
        else:
            match = peer["match"]
            if not isinstance(match, str):
                return _rejected("invalid_match")
            await list_visible(
                client,
                "synthetic",
                "sample_item",
                service=True,
                user=sample_user,
                match=match,
            )
        if producing:
            return {"body": json.loads(captured[0].content), "headers": dict(captured[0].headers)}
        return _accepted()
    except (BridgeError, VisibleError, ValueError) as exc:
        if producing:
            raise
        return _rejected(type(exc).__name__)
    finally:
        await client.aclose()


async def _jwks(body: dict[str, Any]) -> dict[str, Any]:
    async def fetch() -> dict[str, Any]:
        return body

    cache = JWKSCache(fetch)
    try:
        for k in body["keys"]:
            await cache.key(k["kid"])
        return _accepted()
    except Unauthorized:
        return _rejected("unauthorized")


async def _sso(kind: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    # Test-only browser state/remote peer. The login route, session binding,
    # PKCE, Ed25519 signatures and outbound OAuth request are actual DF code.
    setup = Setup()
    if kind == "initiate":
        assert body is not None
        setup.client_id = body["client_id"]
    origin = "https://ext.example.com"
    verifier = setup.verify

    def peer(request: httpx.Request) -> httpx.Response:
        if request.url.path == Endpoint.JWKS.value:
            return setup.response(request)
        setup.requests.append(request)
        data = json.loads(request.content)
        assert data["code_verifier"] == setup.expected_verifier
        assert data["redirect_uri"] == origin + "/sso/callback"
        identity = setup.sign(
            "JWT",
            setup.base(300)
            | {
                "aud": setup.client_id,
                "name": "synthetic",
                "tenant_name": "synthetic",
                "auth_time": int(setup.now.timestamp()),
                "nonce": setup.nonce,
            },
        )
        access = setup.sign(
            "zens-user+jwt",
            setup.base(300)
            | {
                "aud": ["zens-api", setup.client_id],
                "cid": setup.client_id,
                "pur": "sso",
                "scope": "openid",
            },
        )
        payload = {
            "id_token": identity,
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": 300,
        }
        if kind == "authorization_response":
            assert body is not None
            payload = body | {"id_token": identity, "access_token": access}
        return httpx.Response(200, json=payload)

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(peer))
    flow = SsoFlow(
        client=client,
        verifier=verifier,
        store=setup.store,
        installation=setup.installed,
        client_credentials=(setup.client_id, "synthetic"),
        public_origin=origin,
        authorization_origin="https://zens.test",
        now=lambda: setup.now,
    )
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.include_router(create_sso_router(flow))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin
        ) as browser:
            if kind == "initiate":
                start = await browser.get("/sso/initiate", params=body)
                return _accepted() if start.status_code == 302 else _rejected("invalid_initiation")
            start = await browser.get("/sso/login")
            assert start.status_code == 302
            query = {
                k: v[0] for k, v in parse_qs(urlsplit(start.headers["location"]).query).items()
            }
            if kind == "authorize":
                return {"body": query}
            setup.nonce = query["nonce"]
            setup.expected_verifier = next(iter(setup.store.states.values())).verifier
            # Bind only the fixture's state placeholder to the actual preceding
            # authorize response. Preserve provided code/error and all other fields.
            params = dict(
                body
                if body is not None and kind != "authorization_response"
                else {"code": b64(b"c" * 32), "iss": "zens"}
            )
            params["state"] = query["state"]
            if any(isinstance(v, (dict, list)) for v in params.values()):
                params = {
                    k: json.dumps(v) if isinstance(v, (dict, list)) else v
                    for k, v in params.items()
                }
            result = await browser.get("/sso/callback", params=params)
            if kind == "page_headers":
                assert result.status_code == 302
                for page in (start, result):
                    assert str(UUID(page.headers["X-Request-ID"])) == page.headers["X-Request-ID"]
                    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
                    assert page.headers["X-Frame-Options"] == "DENY"
                return {"headers": dict(start.headers)}
            if kind == "authorization_code":
                assert result.status_code == 302
                requests = [
                    r for r in setup.requests if r.url.path == Endpoint.OAUTH_EXCHANGE.value
                ]
                assert len(requests) == 1
                return {
                    "body": json.loads(requests[0].content),
                    "headers": dict(requests[0].headers),
                }
            if kind == "callback-error":
                return (
                    _accepted()
                    if result.status_code == 400 and not setup.store.states
                    else _rejected("callback_error")
                )
            return (
                _accepted()
                if result.status_code == 302 and setup.store.sessions
                else _rejected("invalid_callback")
            )
    finally:
        await client.aclose()
        await setup.client.aclose()


def _settings() -> Any:
    return load_settings(
        base_env(
            DF_PUBLIC_URL="https://ext.example.com",
            DF_CALLBACK_URL="http://10.0.0.8:8700",
            DF_PAIRING_CODE="zp1_abcdefghijklmnopqrstuvwxyz234567",
        ),
        Role.SERVER,
    )


async def _registry(pair: bool, response: dict[str, Any] | None = None) -> dict[str, Any]:
    # SQL recording dependency only supplies local unpaired or paired context;
    # these test actual producers/parsers but not persistence/RLS.
    settings = _settings()
    doc = manifest(settings)
    cid = uuid4()
    recorded: list[httpx.Request] = []

    def peer(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        if pair:
            return httpx.Response(401, json={"error": {"code": "pairing_code_invalid"}})
        return httpx.Response(
            200,
            json=response
            if response is not None
            else {
                "protocol_version": "1.0",
                "status": "active",
                "scopes": {"requested": list(SCOPES), "allowed": list(SCOPES)},
                "manifest_warnings": [],
            },
        )

    client = ZensClient(settings.zens_url, transport=httpx.MockTransport(peer))
    try:
        if pair:
            try:
                await pair_once(
                    cast(Database, ReplicaDb(values=[True, None], epoch_settings=settings)),
                    settings,
                    client,
                )
            except BridgeError as e:
                assert e.code == "pairing_code_invalid"
        else:
            row = {
                "state": "paired",
                "client_id": cid,
                "zens_url": settings.zens_url,
                "base_url": doc["base_url"],
                "web_origin": doc["web_origin"],
                "manifest": doc | {"version": "older"},
            }
            credential = "zcs_" + "a" * 43
            ciphertext = seal(
                settings.master_key, credential.encode(), platform_aad("zens_client_secret", 1)
            )
            key = {
                "version": 1,
                "kek_id": ciphertext.kek_id,
                "wrapped_dek": ciphertext.wrapped_dek,
                "dek_nonce": ciphertext.dek_nonce,
                "nonce": ciphertext.nonce,
                "ciphertext": ciphertext.ciphertext,
            }
            db = ReplicaDb(rows=[row, key, key], epoch_settings=settings)
            try:
                changed = await sync_manifest(
                    cast(Database, db), settings, client, (str(cid), credential)
                )
            except PairingError as e:
                return _rejected(str(e))
            assert changed
            if response is not None:
                return (
                    _accepted()
                    if any(x[0] == "execute" and "UPDATE df.zens_link" in x[1] for x in db.calls)
                    else _rejected("not_updated")
                )
        assert len(recorded) == 1
        return {"body": json.loads(recorded[0].content), "headers": dict(recorded[0].headers)}
    finally:
        await client.aclose()


async def _upsert(dry_run: bool) -> dict[str, Any]:
    setup = Setup()
    recorded: list[httpx.Request] = []

    def peer(request: httpx.Request) -> httpx.Response:
        if request.url.path == Endpoint.OAUTH_EXCHANGE.value:
            token = setup.sign(
                "zens-sa+jwt",
                setup.base(600)
                | {
                    "sub": setup.account,
                    "aud": ["zens-api"],
                    "cid": setup.client_id,
                    "scope": "records.write ontology.read",
                },
            )
            return httpx.Response(
                200,
                json={
                    "access_token": token,
                    "token_type": "Bearer",
                    "expires_in": 600,
                    "installation_id": setup.install,
                    "service_account_id": setup.account,
                },
            )
        recorded.append(request)
        return httpx.Response(
            200,
            json={
                "summary": {"created": 1, "updated": 0, "unchanged": 0, "failed": 0},
                "results": [{"index": 0, "status": "created", "id": str(uuid4()), "version": 1}],
            },
        )

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(peer))
    cache = ServiceTokenCache(
        client,
        setup.verify,
        (setup.client_id, "synthetic"),
        tenant_id=setup.tenant,
        installation_id=setup.install,
        account_id=setup.account,
        now=lambda: setup.now.timestamp(),
    )
    api = MasterRecordClient(
        client,
        cache,
        setup.verify,
        tenant=UUID(setup.tenant),
        installation=UUID(setup.install),
        account=UUID(setup.account),
    )
    # Independent real application records; links aren't representable by this
    # product API, and the official matcher must report that missing field.
    rows = [{"code": "IT-0001", "name": "样例条目一"}]
    if not dry_run:
        rows.extend(
            [
                {"code": "IT-0002", "name": "样例条目二(改名)"},
                {"code": "IT-0003", "name": "样例条目三"},
                {"code": "IT-0004", "internal_note": "扩展不该改的字段"},
                {"name": "缺识别键的一条"},
            ]
        )
    try:
        await api.upsert("sample_item", "code" if dry_run else "$identity", rows, dry_run=dry_run)
        assert len(recorded) == 1
        return {"body": json.loads(recorded[0].content), "headers": dict(recorded[0].headers)}
    finally:
        await client.aclose()
        await setup.client.aclose()


async def _token_response_sa(body: dict[str, Any]) -> dict[str, Any]:
    setup = Setup()
    setup.install = body["installation_id"]
    setup.account = body["service_account_id"]
    # JWT placeholder is materialized into an actual Ed25519 token with the
    # public case's scoped identity. All non-token input keys remain unchanged.
    token = setup.sign(
        "zens-sa+jwt",
        setup.base(600)
        | {
            "sub": setup.account,
            "aud": ["zens-api"],
            "cid": setup.client_id,
            "scope": body["scope"],
        },
    )

    def peer(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body | {"access_token": token})

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(peer))
    cache = ServiceTokenCache(
        client,
        setup.verify,
        (setup.client_id, "synthetic"),
        tenant_id=setup.tenant,
        installation_id=setup.install,
        account_id=setup.account,
        now=lambda: setup.now.timestamp(),
    )
    try:
        await cache.get()
        return _accepted()
    except BridgeError as e:
        return _rejected(e.code)
    finally:
        await client.aclose()
        await setup.client.aclose()


async def _action_wire(
    purpose: str, body: dict[str, Any], state_name: str, failure: str | None = None
) -> httpx.Response:
    # Component-level callback: actual Ed25519 token/auth/route/field validation
    # and response mapper, synthetic local action lifecycle outcome, not DB.
    setup = Setup()
    if purpose == "action":
        setup.user = body["confirmed_by"]["id"]
    ref = str(uuid4())
    memory = Memory()
    memory.result = state(state_name, "action_execution_failed" if state_name == "failed" else "")
    if failure is not None:
        memory.fail = ActionFailure(failure)
    seen: set[str] = set()

    async def current() -> bool:
        return True

    async def replay(tid: str, jti: str, purpose: str, exp: int) -> bool:
        if jti in seen:
            return False
        seen.add(jti)
        return True

    app = FastAPI()
    install_error_handlers(app)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(
        create_protocol_router(
            ProtocolContext(
                setup.verify,
                setup.installed,
                replay,
                current,
                action_callbacks=ActionCallbacks(cast(Actions, memory), wait_seconds=0),
            )
        )
    )
    if purpose == "action":
        token = setup.sign(
            "zens-user+jwt",
            setup.base(120)
            | {
                "aud": ["zens-api", setup.client_id],
                "cid": setup.client_id,
                "pur": "action",
                "act": "execute",
                "prv": ref,
                "scope": "records.read",
            },
        )
    else:
        token = setup.sign(
            "zens-call+jwt",
            setup.base(120)
            | {
                "aud": [setup.client_id],
                "cid": setup.client_id,
                "pur": "cancel",
                "act": "cancel",
                "prv": ref,
                "sub": setup.account,
            },
        )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as browser:
            return await browser.post(
                "/zens/v1/proposals/"
                + ref
                + "/"
                + ("execute" if purpose == "action" else "cancel"),
                json=body,
                headers={
                    "Authorization": "Bearer " + token,
                    "ZenS-Protocol-Version": "1.0",
                    "Idempotency-Key": body["proposal_id"],
                },
            )
    finally:
        await setup.client.aclose()


def _action_produce(cid: str) -> dict[str, Any]:
    if cid.startswith("actions.execute."):
        body = {
            "proposal_id": str(uuid4()),
            "tool": "action_propose",
            "confirmed_by": {"id": str(uuid4()), "name": "Synthetic"},
            "confirmed_at": "2027-01-01T00:00:00+00:00",
        }
        purpose = "action"
        status = cid.rsplit(".", 1)[-1]
        failure = {
            "preview_closed": "preview_closed",
            "preview_not_found": "action_run_not_found",
        }.get(status)
        return _message(asyncio.run(_action_wire(purpose, body, status, failure)))
    body = {"proposal_id": str(uuid4()), "reason": "cancelled"}
    status = {
        "cancelled": "canceled",
        "already_executed": "succeeded",
        "already_closed": "expired",
    }[cid.rsplit(".", 1)[-1]]
    return _message(asyncio.run(_action_wire("cancel", body, status)))


class _WireTools(Harness):
    """Actual Tools dispatcher; synthetic backing query/preview and audit only."""

    def __init__(self) -> None:
        super().__init__()
        self.handlers["api_fetch"] = self.fetch
        self.handlers["action_propose"] = self.preview
        self.correlation: tuple[str, str | None] | None = None

    async def query(self, caller: Caller, args: Any) -> Output:
        self.correlation = (caller.zens_id, context_value("zens_request_id"))
        if self.query_failure:
            return await super().query(caller, args)
        return Output(
            "Synthetic query result",
            columns=("条目编号", "名称"),
            rows=(("IT-0001", "样例条目一"),),
            total=1,
        )

    async def fetch(self, caller: Caller, args: Any) -> Output:
        return Output("Synthetic clarification", clarification=True)

    async def preview(self, caller: Caller, args: Any) -> Output:
        return Output(
            "Synthetic action preview",
            preview={
                "ref": str(uuid4()),
                "summary": "Synthetic update",
                "affected_rows": 1,
                "columns": ["条目编号", "当前状态", "改为"],
                "rows": [["IT-0012", "在用", "停用"]],
                "irreversible": True,
                "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
            },
        )


def _tool_produce(cid: str) -> dict[str, Any]:
    tools = _WireTools()
    if cid == "mcp.tools-list.response":
        request = _rpc_request("tools/list", {})
    else:
        name = "sql_query"
        args: dict[str, Any] = {"sql": "SELECT 1", "purpose": "synthetic"}
        if cid == "mcp.tools-call.result.text":
            name, args = "api_fetch", {"dataset": "synthetic"}
        if cid == "actions.preview.valid":
            name, args = (
                "action_propose",
                {"action": "synthetic", "params": {}, "reason": "synthetic"},
            )
        if cid == "mcp.tools-call.result.is-error":
            tools.query_failure = "business"
        if cid == "mcp.tools-call.error.32603":
            tools.query_failure = "internal"
        request = _rpc_request("tools/call", {"name": name, "arguments": args})
    return _message(asyncio.run(_protocol(request, tools=tools)))


async def _ontology_response(body: dict[str, Any]) -> dict[str, Any]:
    # Actual named MasterRecordClient.ontology wire consumer, with a real
    # signed service token. The fixture catalog is empty, so this proves
    # transport-level consumption only, not a successful downstream target
    # object mapping (which correctly requires a matching actual object).
    setup = Setup()
    requests = 0

    def peer(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        if request.url.path == Endpoint.OAUTH_EXCHANGE.value:
            token = setup.sign(
                "zens-sa+jwt",
                setup.base(600)
                | {
                    "sub": setup.account,
                    "aud": ["zens-api"],
                    "cid": setup.client_id,
                    "scope": "ontology.read",
                },
            )
            return httpx.Response(
                200,
                json={
                    "access_token": token,
                    "token_type": "Bearer",
                    "expires_in": 600,
                    "installation_id": setup.install,
                    "service_account_id": setup.account,
                },
            )
        assert request.url.path == Endpoint.ONTOLOGY.value
        requests += 1
        return httpx.Response(200, json=body)

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(peer))
    cache = ServiceTokenCache(
        client,
        setup.verify,
        (setup.client_id, "synthetic"),
        tenant_id=setup.tenant,
        installation_id=setup.install,
        account_id=setup.account,
        now=lambda: setup.now.timestamp(),
    )
    api = MasterRecordClient(
        client,
        cache,
        setup.verify,
        tenant=UUID(setup.tenant),
        installation=UUID(setup.install),
        account=UUID(setup.account),
    )
    try:
        result = await api.ontology()
        assert requests == 1
        # The actual public endpoint returned the received JSON document. Do
        # not transform its contents to invent a mapping target or judge
        # product compatibility using the reference matcher.
        assert result == body
        return _accepted()
    except BridgeError as e:
        return _rejected(e.code)
    finally:
        await client.aclose()
        await setup.client.aclose()


async def _tools_changed_request() -> dict[str, Any]:
    # Actual installed Tools runtime, actual signed service credential and
    # origin-bound notification wire. SQL fixture only supplies local active
    # installation state; separate real-PG test proves post-commit triggering.
    setup = Setup()
    setup.verify = TokenVerifier(
        JWKSCache(setup.client.jwks), setup.client_id, "df", now=lambda: setup.now.timestamp()
    )
    tenant = UUID(setup.tenant)
    install = Installation(UUID(setup.install), UUID(setup.account), scopes=("agent.tools",))
    db = LocalCatalogue(tenant, install.scopes)
    captured: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert db.in_tx == 0
        if request.url.path == Endpoint.OAUTH_EXCHANGE.value:
            token = setup.sign(
                "zens-sa+jwt",
                setup.base(600)
                | {
                    "ext": "df",
                    "sub": setup.account,
                    "aud": ["zens-api"],
                    "cid": setup.client_id,
                    "scope": "agent.tools",
                },
            )
            return httpx.Response(
                200,
                json={
                    "access_token": token,
                    "token_type": "Bearer",
                    "expires_in": 600,
                    "installation_id": setup.install,
                    "service_account_id": setup.account,
                },
            )
        assert request.url.path == Endpoint.TOOLS_CHANGED.value
        captured.append(request)
        return httpx.Response(204)

    def make(_: Settings) -> ZensClient:
        return ZensClient("https://zens.test", transport=httpx.MockTransport(respond))

    paired = paired_fixture(setup, setup.client)
    runtime = BridgeRuntime(cast(Database, db), _settings(), FastAPI(), paired, make=make)
    runtime.include_verified_protocol(paired)
    try:
        await runtime._notify_tools_changed(tenant, install, paired)
        assert len(captured) == 1 and tenant in runtime._catalog_announced
        return {"body": json.loads(captured[0].content), "headers": dict(captured[0].headers)}
    finally:
        await runtime.aclose()


async def _header_consumer(headers: dict[str, str]) -> dict[str, Any]:
    tools = _WireTools()
    # Only the unsigned fixture bearer placeholder is replaced by an actual
    # ephemeral token; all other input headers go through the real middleware.
    response = await _protocol(
        _rpc_request(
            "tools/call",
            {
                "name": "sql_query",
                "arguments": {"sql": "SELECT 1", "purpose": "synthetic"},
            },
        ),
        tools=tools,
        wire_headers=headers,
    )
    expected = headers["ZenS-Request-ID"]
    if (
        response.status_code == 200
        and "result" in response.json()
        and tools.correlation == (expected, expected)
    ):
        return _accepted()
    return _rejected("header_not_accepted")


async def _rotation(body: dict[str, Any]) -> dict[str, Any]:
    settings, row, key = paired_rows()
    db = AdminDb(rows=[row, key, row, key], values=[True], epoch_settings=settings)
    exchanges = 0

    def peer(request: httpx.Request) -> httpx.Response:
        nonlocal exchanges
        assert request.url.path == Endpoint.ROTATE_CREDENTIAL.value
        exchanges += 1
        return httpx.Response(200, json=body)

    try:
        await rotate_pairing_secret(
            cast(Database, db), settings, transport=httpx.MockTransport(peer)
        )
        assert exchanges == 1
        if any(c[0] == "execute" and "UPDATE df.platform_secrets" in c[1] for c in db.calls):
            # Assert the new secret doesn't appear in SQL recording: product
            # sealed it before the synthetic transaction accepted it.
            assert all(body["client_secret"] not in str(c) for c in db.calls)
            return _accepted()
        return _rejected("credential_not_sealed")
    except PairAdminError as e:
        return _rejected(str(e))


async def _org_version(body: dict[str, Any]) -> dict[str, Any]:
    setup = Setup()
    setup.now = datetime.now(UTC)
    tenant = UUID(setup.tenant)
    installation = Installation(
        UUID(setup.install), UUID(setup.account), scopes=("org.read",), tenant_name="Synthetic"
    )
    db = ReplicaDb(
        rows=[
            {"status": "active", "suspended_reason": None},
            {"authz_version": body["authz_version"], "timezone": body["timezone"]},
        ],
        values=[False, True],
    )
    sent = 0

    def peer(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        if request.url.path == Endpoint.OAUTH_EXCHANGE.value:
            token = setup.sign(
                "zens-sa+jwt",
                setup.base(600)
                | {
                    "sub": setup.account,
                    "aud": ["zens-api"],
                    "cid": setup.client_id,
                    "scope": "org.read",
                },
            )
            return httpx.Response(
                200,
                json={
                    "access_token": token,
                    "token_type": "Bearer",
                    "expires_in": 600,
                    "installation_id": setup.install,
                    "service_account_id": setup.account,
                },
            )
        assert request.url.path == Endpoint.ORG_VERSION.value
        sent += 1
        return httpx.Response(200, json=body)

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(peer))
    cache = ServiceTokenCache(
        client,
        setup.verify,
        (setup.client_id, "synthetic"),
        tenant_id=setup.tenant,
        installation_id=setup.install,
        account_id=setup.account,
        now=lambda: setup.now.timestamp(),
    )
    paired = paired_fixture(setup, client)
    runtime = BridgeRuntime(cast(Database, db), _settings(), FastAPI(), paired)
    runtime._tenants[tenant] = _TenantClient(installation, client, cache)
    try:
        await runtime._reconcile(tenant, installation, paired)
        assert sent == 1
        if any(
            c[0] == "fetchval" and "UPDATE df.org_snapshots SET synced_at" in c[1] for c in db.calls
        ):
            return _accepted()
        return _rejected("snapshot_not_refreshed")
    except (BridgeError, SnapshotError) as e:
        return _rejected(type(e).__name__)
    finally:
        await client.aclose()
        await setup.client.aclose()


def produce(case: dict[str, Any], rel: str) -> dict[str, Any]:
    cid = case["id"]
    if cid == "registry.manifest.sample":
        # Actual DF identity/menu/version are not rewritten to the reference sample.
        settings = _settings()
        return {"body": manifest(settings)}
    if cid in {
        "mcp.tools-list.response",
        "mcp.tools-call.result.table",
        "mcp.tools-call.result.text",
        "mcp.tools-call.result.is-error",
        "mcp.tools-call.error.32603",
        "actions.preview.valid",
    }:
        return _tool_produce(cid)
    if cid.startswith(
        ("actions.execute.response.", "actions.execute.error.", "actions.cancel.response.")
    ):
        return _action_produce(cid)
    if cid in {"record-upsert.request", "record-upsert.request.dry-run"}:
        return asyncio.run(_upsert(cid.endswith("dry-run")))
    if cid == "registry.pair.request":
        return asyncio.run(_registry(True))
    if cid == "registry.manifest-update.request":
        return asyncio.run(_registry(False))
    if cid == "identity.sso.authorize":
        return asyncio.run(_sso("authorize"))
    if cid == "identity.token.request.authorization_code":
        return asyncio.run(_sso("authorization_code"))
    if cid == "identity.token.request.client_credentials":
        return asyncio.run(_service_request())
    if cid in {"open-read.authz-visible.check.request", "open-read.authz-visible.list.request"}:
        return asyncio.run(_visible({}, True, cid.split(".")[-2]))
    if cid == "headers.ext-response.page":
        return asyncio.run(_sso("page_headers"))
    if cid == "headers.ext-response":
        return _message(asyncio.run(_protocol(health=True)))
    if cid == "health.degraded":
        return _message(asyncio.run(_protocol(health=True, readiness_failure="db_unreachable")))
    if cid == "health.ok":
        return _message(asyncio.run(_protocol(health=True)))
    if cid == "mcp.tools-changed.request":
        return asyncio.run(_tools_changed_request())
    if cid == "mcp.initialize.response":
        return _message(
            asyncio.run(
                _protocol(
                    _rpc_request(
                        "initialize",
                        {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "zens", "version": "test"},
                        },
                    )
                )
            )
        )
    if cid == "mcp.batch.response":
        return _message(
            asyncio.run(
                _protocol(
                    [
                        _rpc_request("tools/list", {}),
                        _rpc_request("tools/list", {}),
                    ]
                )
            )
        )
    if cid == "mcp.tools-call.error.32602":
        return _message(asyncio.run(_protocol(_rpc_request("tools/call", {"name": "lookup"}))))
    if cid == "mcp.tools-call.error.32601":
        return _message(asyncio.run(_protocol(_rpc_request("unknown", {}))))
    if cid == "errors.ext.unauthorized":
        return _message(asyncio.run(_protocol(_rpc_request("tools/list", {}), invalid_token=True)))
    if cid == "errors.ext.protocol_unsupported":
        return _message(asyncio.run(_protocol(_rpc_request("tools/list", {}), version="2.0")))
    raise NotImplementedError


async def _remote_error(endpoint: Endpoint, message: dict[str, Any]) -> dict[str, Any]:
    # Only the real client's sanitized classification is inspected; neither
    # expected code nor body is returned as a simulated verifier result.
    response = httpx.Response(
        message["status"], json=M.to_plain(message["body"]), headers=message["headers"]
    )
    client = ZensClient("https://zens.test", transport=httpx.MockTransport(lambda _: response))
    kwargs: dict[str, Any] = {}
    if endpoint in {Endpoint.MANIFEST, Endpoint.OAUTH_EXCHANGE}:
        kwargs["basic"] = (str(uuid4()), "synthetic")
    if endpoint in {Endpoint.ORG_VERSION, Endpoint.AUTHZ_VISIBLE, Endpoint.RECORD_UPSERT}:
        kwargs["bearer"] = "synthetic"
    if endpoint is Endpoint.RECORD_UPSERT:
        kwargs.update(
            object_key="sample",
            body={
                "match": "$identity",
                "items": [{"data": {"sample": "synthetic"}}],
                "dry_run": True,
            },
        )
    try:
        await client.request(endpoint, **kwargs)
    except BridgeError as e:
        if e.status == message["status"] and e.code not in {"invalid_response", "invalid_request"}:
            return _accepted()
        return _rejected(e.code)
    finally:
        await client.aclose()
    return _rejected("unexpected_success")


async def _claims(case_id: str, body: dict[str, Any], key_header: bool) -> dict[str, Any]:
    # Public fixture placeholders are context-bound before signing. Only
    # iat/exp, related aud/cid and auth_time placeholders receive live values.
    # Unknown-field injections are preserved throughout the actual verifier.
    typ_for = {
        "sa": "zens-sa+jwt",
        "user-sso": "zens-user+jwt",
        "user-tool": "zens-user+jwt",
        "user-action": "zens-user+jwt",
        "id": "JWT",
        "call-catalog": "zens-call+jwt",
        "call-cancel": "zens-call+jwt",
    }
    kind = case_id.rsplit(".", 1)[-1]
    if key_header:
        family = {"sa": "sa", "user": "user-tool", "id": "id", "call": "call-catalog"}[kind]
        header = body
        claims = _fixture("v1.0/identity/claims-" + family + ".json")
    else:
        family = kind
        header = {"alg": "EdDSA", "typ": typ_for[family], "kid": "synthetic"}
        claims = dict(body)
    now = 1798761600
    claims["iat"], claims["exp"] = now, now + 120
    if "auth_time" in claims:
        claims["auth_time"] = now
    cid = claims.get("cid", claims.get("aud"))
    if family != "id":
        if isinstance(claims["aud"], list):
            claims["aud"] = [cid if x != "zens-api" else x for x in claims["aud"]]
    key = Ed25519PrivateKey.generate()
    prefix = b64(json.dumps(header).encode()) + "." + b64(json.dumps(claims).encode())
    token = prefix + "." + b64(key.sign(prefix.encode()))

    async def jwks() -> dict[str, Any]:
        return {
            "keys": [
                {
                    "alg": "EdDSA",
                    "kid": header["kid"],
                    "kty": "OKP",
                    "crv": "Ed25519",
                    "use": "sig",
                    "x": b64(key.public_key().public_bytes_raw()),
                }
            ]
        }

    async def installed(tid: str, iid: str) -> bool:
        return (tid, iid) == (claims["tid"], claims["iid"])

    claimed: set[str] = set()

    async def replay(tid: str, jti: str, purpose: str, exp: int) -> bool:
        if jti in claimed:
            return False
        claimed.add(jti)
        return True

    verifier = TokenVerifier(JWKSCache(jwks), cid, "sample", now=lambda: now)
    try:
        if family == "sa":
            await verifier.service_account(
                token,
                tenant_id=claims["tid"],
                installation_id=claims["iid"],
                account_id=claims["sub"],
            )
        elif family == "id":
            await verifier.identity(token, nonce=claims["nonce"], installation=installed)
        elif family == "user-sso":
            await verifier.sso_access(
                token, identity={k: claims[k] for k in ("sub", "tid", "iid", "ext")}
            )
        else:
            await verifier.callback(
                "Bearer " + token,
                purpose=claims["pur"],
                installation=installed,
                tool=claims.get("tcl"),
                ref=claims.get("prv"),
                claim_replay=replay,
            )
        return _accepted()
    except Unauthorized:
        return _rejected("unauthorized")


async def _consume_mcp(body: Any) -> dict[str, Any]:
    response = await _protocol(body, tools=_WireTools())
    result = response.json()
    if response.is_success and "result" in result:
        return _accepted()
    return _rejected(str(result.get("error", {}).get("code", "unknown")))


def consume(case: dict[str, Any], rel: str, msg: dict[str, Any]) -> dict[str, Any]:
    cid = case["id"]
    body = M.to_plain(msg["body"])
    try:
        if cid in {"headers.zens-to-ext", "headers.zens-to-ext.mcp"}:
            return asyncio.run(_header_consumer(msg["headers"]))
        if cid == "actions.execute.request" or cid.startswith("actions.cancel.request."):
            purpose = "action" if cid == "actions.execute.request" else "cancel"
            response = asyncio.run(
                _action_wire(purpose, body, "succeeded" if purpose == "action" else "canceled")
            )
            if response.is_success:
                return _accepted()
            return _rejected(response.json().get("error", {}).get("code", "unknown"))
        if cid == "identity.token.response.authorization_code":
            return asyncio.run(_sso("authorization_response", body))
        if cid == "identity.token.response.client_credentials":
            return asyncio.run(_token_response_sa(body))
        if cid == "record-upsert.response.mixed":
            parse_outcomes(body, 5)
            return _accepted()
        if cid == "registry.client-secret.rotate":
            return asyncio.run(_rotation(body))
        if cid == "registry.manifest-update.response":
            return asyncio.run(_registry(False, body))
        if cid == "registry.pair.result":
            parse_pair_result(body)
            return _accepted()
        if cid == "registry.installations.page":
            parse_installations(body["items"], SCOPES)
            return _accepted()
        if cid == "open-read.ontology":
            return asyncio.run(_ontology_response(body))
        if cid == "open-read.org.version":
            return asyncio.run(_org_version(body))
        if cid == "open-read.org.snapshot":
            parse_pages([body])
            return _accepted()
        if cid in {"identity.sso.initiate", "identity.sso.callback", "identity.sso.callback-error"}:
            return asyncio.run(_sso(cid.rsplit(".", 1)[-1], body))
        if cid == "identity.jwks":
            return asyncio.run(_jwks(body))
        if cid == "open-read.authz-visible.check.response":
            return asyncio.run(_visible(body, False, "check"))
        if (
            cid.startswith("open-read.authz-visible.list.")
            and cid != "open-read.authz-visible.list.request"
        ):
            return asyncio.run(_visible(body, False, "list"))
        if cid.startswith(("identity.jose.", "identity.claims.")):
            return asyncio.run(_claims(cid, body, cid.startswith("identity.jose.")))
        if cid in {
            "mcp.initialize.request",
            "mcp.tools-list.request",
            "mcp.batch.request",
            "mcp.tools-call.request",
            "mcp.tools-call.request.trial",
        }:
            return asyncio.run(_consume_mcp(body))
        endpoint = None
        if cid.startswith("registry.pair.error."):
            endpoint = Endpoint.PAIR
        elif cid.startswith("registry.manifest-update.error."):
            endpoint = Endpoint.MANIFEST
        elif cid.startswith("identity.token.error."):
            endpoint = Endpoint.OAUTH_EXCHANGE
        elif cid.startswith("errors.zens."):
            endpoint = Endpoint.ORG_VERSION
        elif cid.startswith("open-read.authz-visible.error."):
            endpoint = Endpoint.AUTHZ_VISIBLE
        elif cid == "record-upsert.error.permission_denied":
            endpoint = Endpoint.RECORD_UPSERT
        if endpoint is not None:
            return asyncio.run(_remote_error(endpoint, msg))
    except (PairingError, SnapshotError, UpstreamError) as exc:
        return _rejected(type(exc).__name__)
    raise NotImplementedError
