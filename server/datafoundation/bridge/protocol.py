"""Phase-one MCP/preview callback protocol shell.

Only authenticated catalogue discovery is functional until P1-13 and P1-15 deliver
business handlers. Unknown tools/previews fail; no operation is reported executed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Request

import datafoundation
from datafoundation.actions.callbacks import ActionCallbacks
from datafoundation.api.errors import ApiError
from datafoundation.bridge.manifest import MCP_VERSION
from datafoundation.bridge.tokens import (
    InstallationLookup,
    ReplayClaim,
    TokenVerifier,
    Unauthorized,
)
from datafoundation.bridge.tools.service import Caller as ToolCaller
from datafoundation.bridge.tools.service import Tools

_REF = re.compile(r"[A-Za-z0-9._:-]{1,128}")


@dataclass(frozen=True)
class ProtocolContext:
    verifier: TokenVerifier
    installation: InstallationLookup
    claim_replay: ReplayClaim
    pairing_current: Callable[[], Awaitable[bool]]
    action_callbacks: ActionCallbacks | None = None
    tools: Tools | None = None


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in items:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _constant(_: str) -> None:
    raise ValueError("nonfinite number")


async def _body(request: Request) -> Any:
    mime = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if mime != "application/json":
        raise ValueError("invalid content type")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 1024 * 1024:
            raise ValueError("request too large")
        raw.extend(chunk)
    return json.loads(raw.decode(), object_pairs_hook=_pairs, parse_constant=_constant)


def _version(request: Request) -> None:
    value = request.headers.get("zens-protocol-version", "")
    if not re.fullmatch(r"1\.(0|[1-9][0-9]*)", value):
        raise ApiError("protocol_unsupported")


def _invalid(id_: str | None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": -32600, "message": "Invalid Request"}}


def _params(id_: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": -32602, "message": "Invalid params"}}


def _unknown(id_: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": -32601, "message": "Method not found"}}


def create_protocol_router(context: ProtocolContext) -> APIRouter:
    router = APIRouter(prefix="/zens/v1")

    async def current() -> None:
        if not await context.pairing_current():
            raise ApiError("unauthorized")

    @router.post("/mcp", include_in_schema=False)
    async def mcp(request: Request) -> dict[str, Any]:
        _version(request)
        await current()
        try:
            claims = await context.verifier.mcp_preflight(
                request.headers.get("authorization", ""), installation=context.installation
            )
        except Unauthorized:
            raise ApiError("unauthorized") from None
        try:
            body = await _body(request)
        except (ValueError, UnicodeError, RecursionError):
            return _invalid(None)
        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
            return _invalid(None)
        id_, method, params = body.get("id"), body.get("method"), body.get("params", {})
        if not isinstance(id_, str) or len(id_) > 128 or not isinstance(method, str):
            return _invalid(None)
        if not isinstance(params, dict):
            return _params(id_)
        if method == "tools/call":
            tool = params.get("name")
            if not isinstance(tool, str):
                return _params(id_)
            if claims.get("pur") != "tool" or claims.get("tcl") != tool:
                raise ApiError("unauthorized")
            if not isinstance(params.get("arguments"), dict):
                return _params(id_)
            if context.tools is None:
                return {
                    "jsonrpc": "2.0",
                    "id": id_,
                    "result": {
                        "content": [{"type": "text", "text": "该工具尚未提供"}],
                        "isError": True,
                    },
                }
            meta = params.get("_meta")
            meta = meta if isinstance(meta, dict) else {}
            try:
                request_id = UUID(str(request.state.request_id))
            except (AttributeError, ValueError):
                request_id = uuid4()
            try:
                zens_id = str(UUID(request.headers.get("zens-request-id", "")))
            except ValueError:
                zens_id = ""
            agent = meta.get("zens/agent_key")
            version = meta.get("zens/agent_version")
            caller = ToolCaller(
                UUID(claims["tid"]),
                UUID(claims["iid"]),
                UUID(claims["sub"]),
                UUID(claims["trn"]),
                request_id,
                tool,
                zens_id,
                agent[:100] if isinstance(agent, str) else "",
                version if type(version) is int and 0 <= version <= 2147483647 else None,
                meta.get("zens/trial") is True,
                frozenset(claims["scope"].split()),
                claims["exp"],
                UUID(claims["cid"]),
            )
            result = await context.tools.call(caller, params["arguments"])
            await current()
            if "rpc_error" in result:
                if result["rpc_error"] == -32602:
                    return {
                        "jsonrpc": "2.0",
                        "id": id_,
                        "error": {
                            "code": -32602,
                            "message": "Invalid params",
                            "data": {"code": "bad_request"},
                        },
                    }
                return {
                    "jsonrpc": "2.0",
                    "id": id_,
                    "error": {
                        "code": -32603,
                        "message": "数据基座内部错误",
                        "data": {"code": result["code"]},
                    },
                }
            return {"jsonrpc": "2.0", "id": id_, "result": result}
        if claims.get("pur") != "catalog":
            raise ApiError("unauthorized")
        if method == "initialize":
            if params.get("protocolVersion") != MCP_VERSION:
                return _params(id_)
            result = {
                "protocolVersion": MCP_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "datafoundation", "version": datafoundation.__version__},
            }
        elif method == "tools/list":
            result = {
                "tools": await context.tools.list(UUID(claims["tid"]), UUID(claims["iid"]))
                if context.tools is not None
                else []
            }
        else:
            return _unknown(id_)
        return {"jsonrpc": "2.0", "id": id_, "result": result}

    async def action(request: Request, ref: str, purpose: str) -> dict[str, Any]:
        _version(request)
        await current()
        if not _REF.fullmatch(ref):
            raise ApiError("bad_request")
        try:
            claims = await context.verifier.callback(
                request.headers.get("authorization", ""),
                purpose=purpose,
                installation=context.installation,
                ref=ref,
                claim_replay=context.claim_replay,
            )
        except Unauthorized:
            raise ApiError("unauthorized") from None
        try:
            body = await _body(request)
        except (ValueError, UnicodeError, RecursionError):
            raise ApiError("bad_request") from None
        if not isinstance(body, dict) or not isinstance(body.get("proposal_id"), str):
            raise ApiError("bad_request")
        if purpose == "action":
            confirmed = body.get("confirmed_by")
            if not isinstance(confirmed, dict) or confirmed.get("id") != claims["sub"]:
                raise ApiError("unauthorized")
        elif body.get("reason") not in ("cancelled", "expired"):
            raise ApiError("bad_request")
        # Preserve the original fail-closed behavior until the production
        # composition supplies a concrete authenticated action handler.
        if context.action_callbacks is None:
            raise ApiError("preview_not_found")
        try:
            request_id = UUID(str(getattr(request.state, "request_id", "")))
        except ValueError:
            request_id = uuid4()
        try:
            zens_id = str(UUID(request.headers.get("zens-request-id", "")))
        except ValueError:
            zens_id = ""
        return await context.action_callbacks.handle(
            purpose,
            claims,
            ref,
            body,
            request_id,
            zens_id,
            request.headers.get("idempotency-key"),
        )

    @router.post("/proposals/{ref}/execute", include_in_schema=False)
    async def execute(request: Request, ref: str) -> dict[str, Any]:
        return await action(request, ref, "action")

    @router.post("/proposals/{ref}/cancel", include_in_schema=False)
    async def cancel(request: Request, ref: str) -> dict[str, Any]:
        return await action(request, ref, "cancel")

    return router
