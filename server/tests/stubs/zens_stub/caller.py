"""桩作为调用方:拉工具目录、调工具、执行与取消回调、健康检查
(03 §9.3、§9.5、§13;17 §5.1「主动调用」)。

外呼一律在锁外做(扩展处理调用时会反过来调桩)。传输可替换:缺省用标准库 urllib(不跟随重定向,
03 §13.1「主程序不跟随 3xx,按失败计」);单元测试与契约适配器换成进程内的假扩展。
每次外呼记进 `stub.calls`:方法、地址、请求头(令牌只记解出的声明,不记原文)、请求体、状态、
扩展回的 `X-Request-ID`。
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from tests.stubs.zens_stub import manifest, signer, tokens
from tests.stubs.zens_stub.http import as_dict, as_list
from tests.stubs.zens_stub.state import Installation, Proposal, iso, parse_ts

if TYPE_CHECKING:
    from tests.stubs.zens_stub.app import ZensStub

MCP_VERSION = "2025-06-18"
MAX_BODY = 1024 * 1024  # 03 §13.1:响应 ≤ 1 MB
MAX_INFLIGHT = 8  # 03 §2.7
TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
REF_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
RESERVED_PARAMS = {
    "tenant_id",
    "user_id",
    "turn_id",
    "conversation_id",
    "agent_id",
    "agent",
    "scope",
    "capabilities",
    "tools",
}
RESULT_LIMIT = 32768
ROW_LIMIT = 200


class TransportError(Exception):
    """外呼没拿到 HTTP 响应:`kind` 取 timeout / connect / denied。"""

    def __init__(self, kind: str, message: str = "") -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    body: bytes


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class UrllibTransport:
    """真外呼(联调与独立运行时用)。"""

    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(_NoRedirect())

    def send(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> Reply:
        req = urllib.request.Request(url, data=body, method=method, headers=headers)  # noqa: S310
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return Reply(resp.status, dict(resp.headers.items()), resp.read(MAX_BODY + 1))
        except urllib.error.HTTPError as err:
            return Reply(err.code, dict(err.headers.items()), err.read(MAX_BODY + 1))
        except TimeoutError as err:
            raise TransportError("timeout", str(err)) from err
        except urllib.error.URLError as err:
            kind = "timeout" if isinstance(err.reason, TimeoutError) else "connect"
            raise TransportError(kind, str(err.reason)) from err


# ---------------------------------------------------------------- 熔断(03 §2.8,单进程)


@dataclass
class Breaker:
    failures: int = 0
    recent: list[tuple[datetime, bool]] = field(default_factory=list)
    state: str = "closed"  # closed | open | half_open
    opened_until: datetime | None = None
    open_seconds: int = 30
    probing: bool = False

    def allow(self, now: datetime) -> bool:
        if self.state == "open" and self.opened_until and now >= self.opened_until:
            self.state = "half_open"
        if self.state == "open":
            return False
        if self.state == "half_open":
            if self.probing:
                return False
            self.probing = True
        return True

    def record(self, now: datetime, ok: bool) -> None:
        self.recent = [(t, r) for t, r in self.recent if now - t < timedelta(seconds=60)] + [
            (now, ok)
        ]
        if self.state == "half_open":
            self.probing = False
            if ok:
                self.state, self.failures, self.open_seconds = "closed", 0, 30
            else:
                self.open_seconds = min(self.open_seconds * 2, 300)
                self._open(now)
            return
        self.failures = 0 if ok else self.failures + 1
        bad = sum(1 for _, r in self.recent if not r)
        if self.failures >= 5 or (len(self.recent) >= 10 and bad * 2 >= len(self.recent)):
            self._open(now)

    def _open(self, now: datetime) -> None:
        self.state = "open"
        self.opened_until = now + timedelta(seconds=self.open_seconds)

    def view(self) -> dict[str, Any]:
        return {"state": self.state, "failures": self.failures, "open_seconds": self.open_seconds}


# ---------------------------------------------------------------- 外呼的公共部分


class CallFailure(Exception):
    """映射后的失败(03 §9.3.7):`status`、`code` 是主服务回智能体的;`counts` = 计入熔断。"""

    def __init__(
        self, status: int, code: str, message: str, counts: bool, detail: Any = None
    ) -> None:
        super().__init__(code)
        self.status, self.code, self.message, self.counts, self.detail = (
            status,
            code,
            message,
            counts,
            detail,
        )

    def view(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status, "code": self.code, "message": self.message}
        if self.detail is not None:
            out["detail"] = self.detail
        return out


def _ext_name(stub: ZensStub, inst: Installation) -> str:
    return str((stub.clients[inst.client_id].manifest or {}).get("name", inst.key))


def _url(stub: ZensStub, inst: Installation, name: str, ref: str = "") -> str:
    client = stub.clients[inst.client_id]
    man = client.manifest or {}
    path = manifest.endpoint(man, name, client.protocol_version or "1.0").replace("{ref}", ref)
    return str(man["base_url"]).rstrip("/") + path


def _headers(
    stub: ZensStub, inst: Installation, token: str, idem: str, mcp: bool
) -> dict[str, str]:
    client = stub.clients[inst.client_id]
    headers = {
        "Authorization": f"Bearer {token}",
        "ZenS-Protocol-Version": client.protocol_version or "1.0",
        "ZenS-Request-ID": str(uuid.uuid4()),
        "Idempotency-Key": idem,
        "User-Agent": "zenS",
        "Content-Type": "application/json",
    }
    if mcp:
        headers["MCP-Protocol-Version"] = MCP_VERSION
        headers["Accept"] = "application/json, text/event-stream"
    return headers


def _send(
    stub: ZensStub,
    inst: Installation | None,
    method: str,
    url: str,
    headers: dict[str, str],
    payload: Any,
    timeout: float,
) -> Reply:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    entry: dict[str, Any] = {"at": iso(stub.now()), "method": method, "url": url, "body": payload}
    entry["headers"] = {k: v for k, v in headers.items() if k != "Authorization"}
    auth_value = headers.get("Authorization", "")
    if auth_value.startswith("Bearer "):
        head, claims, _, _ = tokens.decode_unverified(auth_value[7:])
        entry["token_header"], entry["token_claims"] = head, claims
    with stub.lock:
        stub.calls.append(entry)
    try:
        reply = stub.transport.send(method, url, headers, body, timeout)
    except TransportError as err:
        entry["error"] = err.kind
        raise
    entry["status"] = reply.status
    entry["x_request_id"] = {k.lower(): v for k, v in reply.headers.items()}.get("x-request-id")
    return reply


def _guarded(stub: ZensStub, inst: Installation) -> Breaker:
    """熔断打开或在途已满 → 503 extension_unavailable(不外呼,不计熔断)。"""
    with stub.lock:
        breaker: Breaker = stub.breakers.setdefault(inst.id, Breaker())
        inflight = stub.breakers.setdefault(f"inflight:{inst.id}", [0])
        if not breaker.allow(stub.now()) or inflight[0] >= MAX_INFLIGHT:
            raise CallFailure(
                503, "extension_unavailable", f"{_ext_name(stub, inst)}暂时不可用,请稍后再试", False
            )
        inflight[0] += 1
    return breaker


def _done(stub: ZensStub, inst: Installation, breaker: Breaker, counts_failure: bool) -> None:
    with stub.lock:
        stub.breakers[f"inflight:{inst.id}"][0] -= 1
        breaker.record(stub.now(), not counts_failure)


def _json(reply: Reply) -> Any:
    ctype = {k.lower(): v for k, v in reply.headers.items()}.get("content-type", "")
    if len(reply.body) > MAX_BODY or "application/json" not in ctype:
        raise ValueError("响应超过 1 MB 或不是 JSON")
    return json.loads(reply.body.decode("utf-8"))


def _error_body(value: Any) -> dict[str, Any] | None:
    """扩展的错误形状 `{"error":{"code","message","details"?}}`(03 §13.1)。"""
    if isinstance(value, dict) and isinstance(value.get("error"), dict):
        err: dict[str, Any] = value["error"]
        if isinstance(err.get("code"), str) and isinstance(err.get("message"), str):
            return err
    return None


# ---------------------------------------------------------------- JSON-RPC


def rpc(
    stub: ZensStub,
    inst: Installation,
    method: str,
    params: dict[str, Any],
    token: str,
    idem: str,
    timeout: float,
) -> dict[str, Any]:
    """发一个 JSON-RPC 请求;返回 `{"kind": "result"|"error", ...}`,不合格抛 CallFailure。"""
    rid = f"zens-{uuid.uuid4()}"
    payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
    name = _ext_name(stub, inst)
    try:
        reply = _send(
            stub,
            inst,
            "POST",
            _url(stub, inst, "mcp"),
            _headers(stub, inst, token, idem, True),
            payload,
            timeout,
        )
    except TransportError as err:
        raise CallFailure(
            503, "extension_unavailable", f"{name}暂时不可用,请稍后再试", True
        ) from err
    return parse_rpc(reply, rid, name)


def parse_rpc(reply: Reply, rid: str | None, name: str) -> dict[str, Any]:
    if 300 <= reply.status < 400 or reply.status >= 500:
        raise CallFailure(503, "extension_unavailable", f"{name}暂时不可用,请稍后再试", True)
    if reply.status != 200:
        counts = reply.status in (401, 403)
        raise CallFailure(502, "extension_bad_response", f"{name}拒绝了请求", counts)
    bad = CallFailure(502, "extension_bad_response", f"{name}的回应不合格", True)
    try:
        doc = _json(reply)
    except (ValueError, UnicodeDecodeError) as exc:
        raise bad from exc
    if not isinstance(doc, dict) or doc.get("jsonrpc") != "2.0":
        raise bad
    if "error" in doc and isinstance(doc["error"], dict):
        err = doc["error"]
        if not isinstance(err.get("code"), int) or doc.get("id") not in (rid, None):
            raise bad
        return {"kind": "error", "code": err["code"], "message": str(err.get("message", ""))}
    if doc.get("id") != rid or not isinstance(doc.get("result"), dict):
        raise bad
    return {"kind": "result", "result": doc["result"]}


# ---------------------------------------------------------------- 目录(03 §9.3.1–§9.3.3)


def validate_tools(
    tools: Any, granted: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """§9.3.2 逐个校验;合格的进 tools,不合格的进 rejected(带原因)。"""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    seen: set[str] = set()
    for tool in as_list(tools):
        name = tool.get("name") if isinstance(tool, dict) else None
        reason = _tool_problem(tool, seen, granted)
        if isinstance(name, str):
            seen.add(name)
        if reason is None and len(accepted) >= 50:
            reason = "too_many"
        if reason is None:
            accepted.append(tool)
        else:
            rejected.append({"name": str(name), "reason": reason})
    return accepted, rejected


def _depth(value: Any) -> int:
    if isinstance(value, dict):
        return 1 + max((_depth(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_depth(v) for v in value), default=0)
    return 0


def _refs_ok(value: Any) -> bool:
    if isinstance(value, dict):
        ref = value.get("$ref")
        if ref is not None and not (isinstance(ref, str) and ref.startswith("#/")):
            return False
        return all(_refs_ok(v) for v in value.values())
    if isinstance(value, list):
        return all(_refs_ok(v) for v in value)
    return True


def _tool_problem(tool: Any, seen: set[str], granted: list[str]) -> str | None:
    if (
        not isinstance(tool, dict)
        or not isinstance(tool.get("name"), str)
        or not TOOL_NAME_RE.match(tool["name"])
    ):
        return "bad_name"
    if tool["name"] in seen:
        return "duplicate"
    desc = tool.get("description")
    if not isinstance(desc, str) or not 1 <= len(desc) <= 1024:
        return "bad_description"
    ann = as_dict(tool.get("annotations"))
    title = tool.get("title", ann.get("title"))
    if title is not None and (not isinstance(title, str) or len(title) > 30):
        return "bad_title"
    schema = tool.get("inputSchema")
    if (
        not isinstance(schema, dict)
        or schema.get("type") != "object"
        or len(json.dumps(schema, ensure_ascii=False).encode("utf-8")) > 8192
        or _depth(schema) > 8
        or not _refs_ok(schema)
    ):
        return "bad_schema"
    props = as_dict(schema.get("properties"))
    if set(props) & RESERVED_PARAMS:
        return "reserved_param"
    meta = as_dict(tool.get("_meta"))
    side = meta.get("zens/side_effect")
    if side not in ("none", "proposal"):
        return "missing_side_effect"
    if ann.get("readOnlyHint") is not (side == "none"):
        return "annotation_mismatch"
    if side == "proposal" and "agent.actions" not in granted:
        return "scope_missing"
    return None


def pull_catalog(stub: ZensStub, installation_id: str) -> dict[str, Any]:
    """initialize(需要时)+ tools/list,校验后写进安装的目录并返回。"""
    inst = stub.installations[installation_id]
    now = stub.now()
    catalog = inst.catalog
    try:
        breaker = _guarded(stub, inst)
    except CallFailure as err:
        catalog["error"] = err.code
        return catalog
    failed = True
    try:
        if inst.initialized_at is None or now - inst.initialized_at > timedelta(hours=24):
            _initialize(stub, inst)
            inst.initialized_at = now
        token, _ = signer.call_token(stub, inst, "catalog")
        out = rpc(
            stub,
            inst,
            "tools/list",
            {},
            token,
            f"catalog:{uuid.uuid4()}",
            stub.config.catalog_timeout,
        )
        if out["kind"] != "result" or not isinstance(out["result"].get("tools"), list):
            raise CallFailure(502, "extension_bad_response", "工具目录不合格", True)
        tools, rejected = validate_tools(out["result"]["tools"], inst.granted_scopes)
        if "nextCursor" in out["result"]:
            rejected.append({"name": "", "reason": "paging_ignored"})
        catalog.update(status="ok", tools=tools, rejected=rejected, fetched_at=iso(now), error="")
        failed = bool(rejected) and not tools  # 全被拒按「定义不合格」计入熔断
    except CallFailure as err:
        inst.initialized_at = None
        catalog.update(status="error", error=err.code)
    finally:
        _done(stub, inst, breaker, failed)
    return catalog


def _initialize(stub: ZensStub, inst: Installation) -> None:
    token, _ = signer.call_token(stub, inst, "catalog")
    params = {
        "protocolVersion": MCP_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "zens", "version": stub.config.zens_version},
    }
    out = rpc(
        stub,
        inst,
        "initialize",
        params,
        token,
        f"catalog:{uuid.uuid4()}",
        stub.config.catalog_timeout,
    )
    result = out.get("result") or {}
    caps = result.get("capabilities")
    if (
        out["kind"] != "result"
        or result.get("protocolVersion") != MCP_VERSION
        or not isinstance(caps, dict)
        or not isinstance(caps.get("tools"), dict)
    ):
        raise CallFailure(502, "extension_bad_response", "initialize 回应不合格", True)


# ---------------------------------------------------------------- 调工具(§9.3.5–§9.3.7)


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace("\x00", "\ufffd")
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def normalize_result(key: str, tool: str, result: dict[str, Any]) -> dict[str, Any]:
    """§9.3.6:模型实际会看到的 result;任何输入下序列化 ≤ 32768 字节、rows ≤ 200。"""
    notices: list[str] = []
    content = as_list(result.get("content"))
    texts = [
        c["text"]
        for c in content
        if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)
    ]
    other = len(content) - len(texts)
    if other:
        notices.append(f"已省略 {other} 项非文本内容")
    text = _clean("\n\n".join(texts))
    out: dict[str, Any] = {"extension": key, "tool": tool, "text": text}
    sc = result.get("structuredContent")
    table = _table(sc)
    truncated = False
    if table is not None:
        total = table.get("total", len(table["rows"]))
        if len(table["rows"]) > ROW_LIMIT:
            table["rows"] = table["rows"][:ROW_LIMIT]
            truncated = True
            notices.append(f"结果超过 {ROW_LIMIT} 行,只给出前 {ROW_LIMIT} 行(共 {total} 行)")
        out["table"] = table
    elif sc is not None and not text:
        out["text"] = _clean(json.dumps(sc, ensure_ascii=False))
    out["truncated"], out["notice"] = truncated, ";".join(notices)
    return _fit(out)


def _table(sc: Any) -> dict[str, Any] | None:
    if not isinstance(sc, dict):
        return None
    cols, rows = sc.get("columns"), sc.get("rows")
    if not (
        isinstance(cols, list) and 1 <= len(cols) <= 50 and all(isinstance(c, str) for c in cols)
    ):
        return None
    if not (
        isinstance(rows, list) and all(isinstance(r, list) and len(r) == len(cols) for r in rows)
    ):
        return None
    table: dict[str, Any] = {"columns": cols, "rows": [[_clean(c) for c in r] for r in rows]}
    if isinstance(sc.get("total"), int) and not isinstance(sc.get("total"), bool):
        table["total"] = sc["total"]
    return table


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _fit(out: dict[str, Any]) -> dict[str, Any]:
    if _size(out) <= RESULT_LIMIT:
        return out
    out["truncated"] = True
    out["notice"] = (out["notice"] + ";" if out["notice"] else "") + "结果超过 32 KB,已截断"
    if "table" in out:
        rows = out["table"]["rows"]
        lo, hi = 0, len(rows)
        while lo < hi:  # 二分找能放下的最多行数
            mid = (lo + hi + 1) // 2
            out["table"]["rows"] = rows[:mid]
            lo, hi = (mid, hi) if _size(out) <= RESULT_LIMIT else (lo, mid - 1)
        out["table"]["rows"] = rows[:lo]
    if _size(out) > RESULT_LIMIT:
        text, suffix = out["text"], "…(已截断)"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            out["text"] = text[:mid] + suffix
            lo, hi = (mid, hi) if _size(out) <= RESULT_LIMIT else (lo, mid - 1)
        out["text"] = text[:lo] + suffix
    return out


def call_tool(
    stub: ZensStub,
    installation_id: str,
    user_id: str,
    tool: str,
    arguments: dict[str, Any],
    **meta: Any,
) -> dict[str, Any]:
    """返回 `{"result": …}`(none 级)、`{"proposal": …}`(proposal 级)或 `{"error": …}`。"""
    inst = stub.installations[installation_id]
    tenant = stub.tenants[inst.tenant_id]
    defn = next((t for t in inst.catalog.get("tools", []) if t["name"] == tool), None)
    side = (defn or {}).get("_meta", {}).get("zens/side_effect", meta.get("side_effect", "none"))
    turn = meta.get("turn_id") or str(uuid.uuid4())
    trial = bool(meta.get("trial", False))
    params = {
        "name": tool,
        "arguments": {k: v for k, v in arguments.items() if k not in RESERVED_PARAMS},
        "_meta": {
            "zens/turn_id": turn,
            "zens/tenant_id": tenant.id,
            "zens/agent_key": meta.get("agent_key", "stub_agent"),
            "zens/agent_version": None if trial else meta.get("agent_version", 1),
            "zens/channel": meta.get("channel", "web"),
            "zens/trial": trial,
            "zens/locale": "zh-CN",
            "zens/timezone": stub.config.timezone,
            "zens/request_id": str(uuid.uuid4()),
        },
    }
    try:
        breaker = _guarded(stub, inst)
    except CallFailure as err:
        return {"error": err.view()}
    user = tenant.members[user_id]
    token, _ = signer.user_token(
        stub, inst, user, "tool", signer.tool_scopes(inst), {"trn": turn, "tcl": tool}
    )
    counts = True
    try:
        out = rpc(
            stub,
            inst,
            "tools/call",
            params,
            token,
            f"tool:{turn}:{uuid.uuid4()}",
            stub.config.tool_call_timeout,
        )
        value = _interpret(stub, inst, user_id, tool, side, out, arguments)
        counts = False
        return value
    except CallFailure as err:
        counts = err.counts
        return {"error": err.view()}
    finally:
        _done(stub, inst, breaker, counts)


def _interpret(
    stub: ZensStub,
    inst: Installation,
    user_id: str,
    tool: str,
    side: str,
    out: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    name = _ext_name(stub, inst)
    if out["kind"] == "error":
        if out["code"] == -32602:
            return {
                "error": {
                    "status": 422,
                    "code": "invalid_arguments",
                    "message": out["message"][:500],
                    "rpc_code": -32602,
                }
            }
        raise CallFailure(
            502, "extension_bad_response", f"{name}处理请求出错", True, {"rpc_code": out["code"]}
        )
    result = out["result"]
    if result.get("isError") is True:
        text = "\n\n".join(
            c.get("text", "") for c in result.get("content", []) if isinstance(c, dict)
        )
        return {"error": {"status": 422, "code": "external_tool_error", "message": text[:2000]}}
    if side != "proposal":
        return {"result": normalize_result(inst.key, tool, result)}
    preview = (result.get("_meta") or {}).get("zens/preview")
    web_origin = (stub.clients[inst.client_id].manifest or {}).get("web_origin")
    problem, cleaned = validate_preview(preview, stub.now(), web_origin)
    if problem is not None:
        raise CallFailure(
            502, "extension_bad_response", f"{name}的预览不合格", True, {"field": problem}
        )
    return {"proposal": _create_proposal(stub, inst, user_id, tool, cleaned)}


def validate_preview(
    preview: Any, now: datetime, web_origin: str | None
) -> tuple[str | None, dict[str, Any]]:
    """§9.5.1:返回 (第一个不合格的字段, 规整后的预览)。"""
    if not isinstance(preview, dict):
        return "preview", {}
    p = dict(preview)
    if not isinstance(p.get("ref"), str) or not REF_RE.match(p["ref"]):
        return "ref", p
    if not isinstance(p.get("summary"), str) or not 1 <= len(p["summary"]) <= 200:
        return "summary", p
    rows_n = p.get("affected_rows")
    if rows_n is not None and (
        not isinstance(rows_n, int) or isinstance(rows_n, bool) or rows_n < 0
    ):
        return "affected_rows", p
    cols = p.get("columns")
    if (
        not isinstance(cols, list)
        or len(cols) > 12
        or not all(isinstance(c, str) and 1 <= len(c) <= 40 for c in cols)
    ):
        return "columns", p
    rows = p.get("rows")
    scalar = (str, int, float, bool, type(None))
    if not isinstance(rows, list) or not all(
        isinstance(r, list) and len(r) == len(cols) and all(isinstance(c, scalar) for c in r)
        for r in rows
    ):
        return "rows", p
    p["truncated"] = len(rows) > 20
    p["rows"] = [
        [c[:200] + "…" if isinstance(c, str) and len(c) > 200 else c for c in r] for r in rows[:20]
    ]
    if not isinstance(p.get("irreversible"), bool):
        return "irreversible", p
    try:
        exp = parse_ts(p["expires_at"])
        if exp.tzinfo is None:
            raise ValueError("缺时区")
    except (KeyError, TypeError, ValueError):
        return "expires_at", p
    if not now + timedelta(seconds=60) < exp <= now + timedelta(hours=24):
        return "expires_at", p
    url = p.get("detail_url")
    if url is not None and (
        not isinstance(url, str) or not web_origin or not _under(url, web_origin)
    ):
        return "detail_url", p
    return None, p


def _under(url: str, origin: str) -> bool:
    a, b = urlsplit(url), urlsplit(origin)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc) and bool(a.scheme)


def _create_proposal(
    stub: ZensStub, inst: Installation, user_id: str, tool: str, preview: dict[str, Any]
) -> dict[str, Any]:
    now = stub.now()
    expires = min(now + timedelta(minutes=30), parse_ts(preview["expires_at"]))
    prop = Proposal(
        str(uuid.uuid4()), inst.id, inst.tenant_id, user_id, tool, preview["ref"], preview, expires
    )
    with stub.lock:
        stub.proposals[prop.id] = prop
    items = [{"action": "external_action", "text": preview["summary"]}]
    return {
        "proposal_id": prop.id,
        "summary": preview["summary"],
        "items": items,
        "status": "pending",
        "expires_at": iso(expires),
    }


# ------------------------------------------------ 执行与取消(§9.5.3–§9.5.5、§13.4–§13.5)


def confirm(stub: ZensStub, proposal_id: str, replay: bool = False) -> dict[str, Any]:
    prop = stub.proposals[proposal_id]
    inst = stub.installations[prop.installation_id]
    with stub.lock:
        if prop.status == "pending" and stub.now() >= prop.expires_at:
            prop.status = "expired"
        if prop.status != "pending":
            return {"status": prop.status, "code": "proposal_decided"}
        client = stub.clients[inst.client_id]
        if (
            inst.status != "active"
            or client.status != "active"
            or not {"agent.tools", "agent.actions"} <= set(inst.granted_scopes)
        ):
            prop.status, prop.error_message = "failed", "扩展已停用"
            return proposal_view(prop)
    try:
        breaker = _guarded(stub, inst)
    except CallFailure as err:
        return {"status": prop.status, "error": err.view()}
    prop.status = "executing"
    try:
        _execute(stub, prop, inst, breaker, replay)
    finally:
        with stub.lock:
            stub.breakers[f"inflight:{inst.id}"][0] -= 1
    return proposal_view(prop)


def poll(stub: ZensStub, proposal_id: str, replay: bool = False) -> dict[str, Any]:
    """重查(§9.5.4):同一个 Idempotency-Key、新签的代表令牌再调一次执行回调。"""
    prop = stub.proposals[proposal_id]
    if prop.status != "executing":
        return proposal_view(prop)
    inst = stub.installations[prop.installation_id]
    breaker = stub.breakers.setdefault(inst.id, Breaker())
    _execute(stub, prop, inst, breaker, replay)
    return proposal_view(prop)


def _execute(
    stub: ZensStub, prop: Proposal, inst: Installation, breaker: Breaker, replay: bool
) -> None:
    tenant = stub.tenants[inst.tenant_id]
    user = tenant.members[prop.user_id]
    if replay and prop.last_token:
        token = prop.last_token  # 故意重放同一 jti(17 §5.1)
    else:
        token, _ = signer.user_token(
            stub,
            inst,
            user,
            "action",
            signer.tool_scopes(inst),
            {"prv": prop.ref, "act": "execute"},
        )
        prop.last_token = token
    body = {
        "proposal_id": prop.id,
        "tool": prop.tool,
        "confirmed_by": {"id": user.id, "name": user.name},
        "confirmed_at": iso(stub.now()),
    }
    headers = _headers(stub, inst, token, prop.id, False)
    try:
        reply = _send(
            stub,
            inst,
            "POST",
            _url(stub, inst, "action_execute", prop.ref),
            headers,
            body,
            stub.config.execute_timeout,
        )
    except TransportError:
        breaker.record(stub.now(), False)
        return  # 结果未知,保持 executing(第 9 步)
    verdict = execute_verdict(reply)
    breaker.record(stub.now(), not verdict["counts"])
    if verdict["outcome"] == "succeeded":
        prop.status = "executed"
        prop.result = {
            "items": [
                {
                    "action": "external_action",
                    "summary": verdict["summary"],
                    "affected_rows": verdict.get("affected_rows"),
                }
            ]
        }
    elif verdict["outcome"] == "failed":
        prop.status, prop.error_message = "failed", verdict["message"][:500]


def execute_verdict(reply: Reply) -> dict[str, Any]:
    """把执行回调的回应归到 §9.5.3 第 6–9 步之一;`valid` = 回应是合格的协议报文。"""
    try:
        doc = _json(reply)
    except (ValueError, UnicodeDecodeError):
        doc = None
    err = _error_body(doc)
    if reply.status == 200 and isinstance(doc, dict):
        status = doc.get("status")
        if status == "succeeded" and isinstance(doc.get("summary"), str):
            return {
                "outcome": "succeeded",
                "summary": doc["summary"],
                "affected_rows": doc.get("affected_rows"),
                "counts": False,
                "valid": True,
            }
        if status == "failed" and isinstance(doc.get("summary"), str):
            return {"outcome": "failed", "message": doc["summary"], "counts": False, "valid": True}
        if status == "running":
            return {"outcome": "unknown", "counts": False, "valid": True}
    if reply.status == 404 and err and err["code"] == "preview_not_found":
        return {
            "outcome": "failed",
            "message": "扩展找不到这份预览(可能已过期)",
            "counts": False,
            "valid": True,
        }
    if reply.status == 409 and err and err["code"] == "preview_closed":
        return {
            "outcome": "failed",
            "message": "预览已被取消或已过期",
            "counts": False,
            "valid": True,
        }
    if reply.status in (401, 403):
        msg = "扩展拒绝了主程序的凭证,请联系管理员检查扩展接入"
        return {"outcome": "failed", "message": msg, "counts": True, "valid": err is not None}
    if 400 <= reply.status < 500 and err is not None:
        return {
            "outcome": "failed",
            "message": f"扩展拒绝了执行请求:{err['message']}",
            "counts": False,
            "valid": True,
        }
    return {"outcome": "unknown", "counts": True, "valid": False}


def cancel(
    stub: ZensStub, proposal_id: str, reason: str = "cancelled", replay: bool = False
) -> dict[str, Any]:
    prop = stub.proposals[proposal_id]
    inst = stub.installations[prop.installation_id]
    with stub.lock:
        if prop.status == "pending":
            prop.status = "expired" if reason == "expired" else "cancelled"
    if replay and prop.last_token:
        token = prop.last_token
    else:
        token, _ = signer.call_token(stub, inst, "cancel", {"prv": prop.ref, "act": "cancel"})
        prop.last_token = token
    headers = _headers(stub, inst, token, prop.id, False)
    body = {"proposal_id": prop.id, "reason": reason}
    try:
        reply = _send(
            stub,
            inst,
            "POST",
            _url(stub, inst, "action_cancel", prop.ref),
            headers,
            body,
            stub.config.cancel_timeout,
        )
    except TransportError as err:
        return {"done": False, "error": err.kind, "proposal": proposal_view(prop)}
    return {**cancel_verdict(reply), "proposal": proposal_view(prop)}


def cancel_verdict(reply: Reply) -> dict[str, Any]:
    try:
        doc = _json(reply)
    except (ValueError, UnicodeDecodeError):
        doc = None
    if (
        reply.status == 200
        and isinstance(doc, dict)
        and doc.get("status") in ("cancelled", "already_executed", "already_closed")
    ):
        return {"done": True, "status": doc["status"], "valid": True}
    err = _error_body(doc)
    if reply.status == 404 and err and err["code"] == "preview_not_found":
        return {"done": True, "status": "not_found", "valid": True}  # 主程序视同成功(§13.5)
    return {"done": False, "status": None, "valid": err is not None and 400 <= reply.status < 500}


def proposal_view(prop: Proposal) -> dict[str, Any]:
    return {
        "id": prop.id,
        "status": prop.status,
        "ref": prop.ref,
        "result": prop.result,
        "error_message": prop.error_message,
        "expires_at": iso(prop.expires_at),
    }


# ---------------------------------------------------------------- 健康检查(§13.6)


def health(stub: ZensStub, man: dict[str, Any], version: str) -> dict[str, Any]:
    url = str(man["base_url"]).rstrip("/") + manifest.endpoint(man, "health", version)
    try:
        reply = _send(
            stub, None, "GET", url, {"User-Agent": "zenS"}, None, stub.config.health_timeout
        )
    except TransportError as err:
        return {"ok": False, "reason": "denied" if err.kind == "denied" else "timeout"}
    if reply.status != 200:
        return {"ok": False, "reason": "http_status", "status": reply.status}
    try:
        doc = _json(reply)
    except (ValueError, UnicodeDecodeError):
        return {"ok": False, "reason": "bad_body"}
    return {"ok": True, "body": doc} if health_body_ok(doc) else {"ok": False, "reason": "bad_body"}


def health_body_ok(doc: Any) -> bool:
    if not isinstance(doc, dict) or doc.get("status") not in ("ok", "degraded"):
        return False
    proto = doc.get("protocol")
    if not isinstance(proto, dict) or not all(
        isinstance(proto.get(k), str) and manifest.PROTO_RE.match(proto[k]) for k in ("min", "max")
    ):
        return False
    try:
        parse_ts(str(doc.get("time")))
    except ValueError:
        return False
    return isinstance(doc.get("version"), str)


def page_headers_ok(headers: dict[str, str]) -> bool:
    """扩展浏览器页面的防嵌入头(§13.1「页面嵌入」);联调时检查扩展的登录发起与回调页面。"""
    low = {k.lower(): v for k, v in headers.items()}
    return (
        "frame-ancestors 'none'" in low.get("content-security-policy", "")
        and low.get("x-frame-options") == "DENY"
    )
