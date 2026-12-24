"""扩展清单校验与协议协商(03 §3.1 Schema、§3.2 的 11 条规则、§2.10 协商)。

全部问题一次返回:`[{"path","code","message"}]`,最多 50 条;不认识的键记进 `manifest_warnings`
(最多 20 条,03 §3.1 末段)。Schema 部分按 §3.1 手写,不引入通用 JSON Schema 库(桩只用标准库)。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from tests.stubs.zens_stub.http import as_dict, as_list

SCOPES = (
    "openid",
    "org.read",
    "ontology.read",
    "records.read",
    "records.write",
    "authz.check",
    "agent.tools",
    "agent.actions",
    "app.menu",
    "notify.send",
    "events.subscribe",
)
SA_SCOPES = tuple(s for s in SCOPES if s != "openid")  # 03 §2.5「服务账号令牌」列
USER_SCOPES = ("openid", "ontology.read", "records.read", "authz.check")  # 「代表用户令牌」列
RESERVED_KEYS = ("zens", "sys", "system", "builtin")
KEY_RE = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")
PROTO_RE = re.compile(r"^[1-9][0-9]*\.(0|[1-9][0-9]*)$")
ORIGIN_RE = re.compile(r"^https?://[^/?#@]+$")
WEB_URL_RE = re.compile(r"^https?://[^/?#@]+(/[^#]*)?$")
PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]*$")
REF_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]*\{ref\}[A-Za-z0-9._~/-]*$")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.-]+)?$")
MAX_BYTES = 65536
ENDPOINT_DEFAULTS = {
    "mcp": "/zens/v{M}/mcp",
    "action_execute": "/zens/v{M}/proposals/{ref}/execute",
    "action_cancel": "/zens/v{M}/proposals/{ref}/cancel",
    "health": "/zens/v{M}/health",
    "events": "/zens/v{M}/events",
}
TOP_KEYS = {
    "schema",
    "key",
    "name",
    "description",
    "version",
    "protocol",
    "base_url",
    "web_origin",
    "endpoints",
    "sso",
    "menu_entries",
    "scopes",
}


@dataclass
class Check:
    problems: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add(self, path: str, code: str, message: str) -> None:
        if len(self.problems) < 50:
            self.problems.append({"path": path, "code": code, "message": message})

    def warn(self, path: str) -> None:
        if len(self.warnings) < 20:
            self.warnings.append(path)

    def codes(self) -> list[str]:
        return [p["code"] for p in self.problems]


def version_tuple(text: str) -> tuple[int, int]:
    major, minor = text.split(".")
    return int(major), int(minor)


def negotiate(supported: list[str], offered: dict[str, Any]) -> str | None:
    """两边都支持的最高版本;没有共同版本返回 None(03 §2.10「协商」)。"""
    try:
        low, high = version_tuple(offered["min"]), version_tuple(offered["max"])
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    common = [v for v in supported if low <= version_tuple(v) <= high]
    return max(common, key=version_tuple) if common else None


def _string(
    c: Check, m: dict[str, Any], key: str, lo: int, hi: int, pat: re.Pattern[str] | None
) -> None:
    value = m.get(key)
    if not isinstance(value, str) or not lo <= len(value) <= hi or (pat and not pat.match(value)):
        c.add(f"/{key}", "schema", f"{key} 不符合清单 Schema")


def _schema(c: Check, m: dict[str, Any]) -> None:
    for key in ("schema", "key", "name", "version", "protocol", "base_url", "scopes"):
        if key not in m:
            c.add(f"/{key}", "schema", f"缺少必填键 {key}")
    for key in sorted(set(m) - TOP_KEYS):
        c.warn(f"/{key}")
    if "schema" in m and m["schema"] != "zens-extension-manifest/1":
        c.add("/schema", "schema", "schema 须为 zens-extension-manifest/1")
    if "key" in m:
        _string(c, m, "key", 2, 20, KEY_RE)
    if "name" in m:
        _string(c, m, "name", 1, 30, None)
    if "description" in m:
        _string(c, m, "description", 0, 200, None)
    if "version" in m:
        _string(c, m, "version", 0, 40, VERSION_RE)
    _schema_protocol(c, m)
    for key in ("base_url", "web_origin"):
        if key in m:
            _string(c, m, key, 0, 200, ORIGIN_RE)
    _schema_endpoints(c, m)
    _schema_sso(c, m)
    _schema_menu(c, m)
    _schema_scopes(c, m)


def _schema_protocol(c: Check, m: dict[str, Any]) -> None:
    proto = m.get("protocol")
    if "protocol" not in m:
        return
    if not isinstance(proto, dict):
        c.add("/protocol", "schema", "protocol 须是对象")
        return
    for key in ("min", "max"):
        value = proto.get(key)
        if not isinstance(value, str) or not PROTO_RE.match(value):
            c.add(f"/protocol/{key}", "schema", f"protocol.{key} 须形如 1.0")


def _schema_endpoints(c: Check, m: dict[str, Any]) -> None:
    eps = m.get("endpoints")
    if eps is None:
        return
    if not isinstance(eps, dict):
        c.add("/endpoints", "schema", "endpoints 须是对象")
        return
    for key, value in eps.items():
        if key not in ENDPOINT_DEFAULTS:
            c.warn(f"/endpoints/{key}")
            continue
        pat = REF_PATH_RE if key.startswith("action_") else PATH_RE
        if not isinstance(value, str) or len(value) > 200 or not pat.match(value):
            c.add(f"/endpoints/{key}", "schema", f"endpoints.{key} 不是合法路径")


def _schema_sso(c: Check, m: dict[str, Any]) -> None:
    sso = m.get("sso")
    if sso is None:
        return
    if not isinstance(sso, dict) or "redirect_uris" not in sso or "initiate_login_uri" not in sso:
        c.add("/sso", "schema", "sso 须含 redirect_uris 与 initiate_login_uri")
        return
    uris = sso["redirect_uris"]
    if (
        not isinstance(uris, list)
        or not 1 <= len(uris) <= 5
        or len(set(map(str, uris))) != len(uris)
    ):
        c.add("/sso/redirect_uris", "schema", "redirect_uris 须是 1–5 个不重复的网址")
        uris = as_list(uris)
    for i, uri in enumerate(uris):
        if not isinstance(uri, str) or len(uri) > 500 or not WEB_URL_RE.match(uri):
            c.add(f"/sso/redirect_uris/{i}", "schema", "回调地址不是合法网址")
    init = sso["initiate_login_uri"]
    if not isinstance(init, str) or len(init) > 500 or not WEB_URL_RE.match(init):
        c.add("/sso/initiate_login_uri", "schema", "登录发起地址不是合法网址")


def _schema_menu(c: Check, m: dict[str, Any]) -> None:
    entries = m.get("menu_entries")
    if entries is None:
        return
    if not isinstance(entries, list) or len(entries) > 10:
        c.add("/menu_entries", "schema", "menu_entries 须是至多 10 项的数组")
        return
    for i, entry in enumerate(entries):
        base = f"/menu_entries/{i}"
        if not isinstance(entry, dict):
            c.add(base, "schema", "菜单入口须是对象")
            continue
        _string(c, entry, "key", 1, 32, KEY_RE) if "key" in entry else c.add(
            base, "schema", "缺 key"
        )
        _string(c, entry, "label", 1, 20, None) if "label" in entry else c.add(
            base, "schema", "缺 label"
        )
        if "icon" in entry:
            _string(c, entry, "icon", 0, 40, None)
        url = entry.get("url")
        if not isinstance(url, str) or len(url) > 500 or not WEB_URL_RE.match(url):
            c.add(f"{base}/url", "schema", "菜单网址不合法")


def _schema_scopes(c: Check, m: dict[str, Any]) -> None:
    scopes = m.get("scopes")
    if "scopes" not in m:
        return
    if not isinstance(scopes, list) or not scopes or len(set(map(str, scopes))) != len(scopes):
        c.add("/scopes", "schema", "scopes 须是非空且不重复的数组")
        return
    for i, scope in enumerate(scopes):
        if scope not in SCOPES:
            c.add(f"/scopes/{i}", "schema", f"不认识的范围 {scope}")


def _urls(m: dict[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    sso = as_dict(m.get("sso"))
    for i, uri in enumerate(sso.get("redirect_uris") or []):
        if isinstance(uri, str):
            out.append((f"/sso/redirect_uris/{i}", uri))
    if isinstance(sso.get("initiate_login_uri"), str):
        out.append(("/sso/initiate_login_uri", sso["initiate_login_uri"]))
    entries = as_list(m.get("menu_entries"))
    for i, entry in enumerate(entries):
        if isinstance(entry, dict) and isinstance(entry.get("url"), str):
            out.append((f"/menu_entries/{i}/url", entry["url"]))
    return out


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _rules(c: Check, m: dict[str, Any], mode: str, major: int) -> None:
    """§3.2 第 3–10 条(第 1、2、11 条在 validate 里)。"""
    if isinstance(m.get("key"), str) and (m["key"] in RESERVED_KEYS or m["key"].startswith("zens")):
        c.add("/key", "reserved_key", "扩展键是保留字")
    proto = as_dict(m.get("protocol"))
    try:
        if version_tuple(proto["min"]) > version_tuple(proto["max"]):
            c.add("/protocol", "bad_range", "protocol.min 大于 protocol.max")
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    eps = as_dict(m.get("endpoints"))
    for key, value in eps.items():
        if (
            key in ENDPOINT_DEFAULTS
            and isinstance(value, str)
            and not value.startswith(f"/zens/v{major}/")
        ):
            c.add(f"/endpoints/{key}", "bad_endpoint", f"端点须以 /zens/v{major}/ 开头")
    web_origin = m.get("web_origin") or m.get("base_url")
    for path, url in _urls(m):
        if isinstance(web_origin, str) and origin_of(url) != web_origin:
            c.add(path, "origin_mismatch", "网址的源须等于 web_origin")
        if mode == "saas" and not url.startswith("https://"):
            c.add(path, "https_required", "SaaS 模式下网址须为 https")
        if "@" in url or "#" in url:
            c.add(path, "bad_url", "网址里不能有用户名密码或片段")
    if (
        mode == "saas"
        and isinstance(m.get("web_origin"), str)
        and not m["web_origin"].startswith("https://")
    ):
        c.add("/web_origin", "https_required", "SaaS 模式下 web_origin 须为 https")
    _scope_dependency(c, m)
    entries = as_list(m.get("menu_entries"))
    keys = [e.get("key") for e in entries if isinstance(e, dict)]
    for i, entry_key in enumerate(keys):
        if entry_key in keys[:i]:
            c.add(f"/menu_entries/{i}/key", "duplicate_key", "菜单入口 key 重复")


def _scope_dependency(c: Check, m: dict[str, Any]) -> None:
    scopes = set(m.get("scopes") or []) if isinstance(m.get("scopes"), list) else set()
    has_sso = isinstance(m.get("sso"), dict)
    has_menu = isinstance(m.get("menu_entries"), list) and len(m["menu_entries"]) > 0
    if scopes & {"openid", "app.menu"} and not has_sso:
        c.add("/sso", "scope_dependency", "申请 openid 或 app.menu 须提供 sso")
    if ("app.menu" in scopes) != has_menu:
        c.add("/menu_entries", "scope_dependency", "app.menu 与 menu_entries 须同时出现")
    if "agent.actions" in scopes and "agent.tools" not in scopes:
        c.add("/scopes", "scope_dependency", "agent.actions 须同时申请 agent.tools")


def validate(
    manifest: Any,
    mode: str = "single_tenant",
    supported: list[str] | None = None,
    previous: dict[str, Any] | None = None,
    op: str = "pair",
) -> Check:
    """按 §3.2 一次给出全部问题。`op = update` 时 key、base_url、web_origin 不能变(第 11 条)。"""
    c = Check()
    if not isinstance(manifest, dict):
        c.add("", "schema", "清单须是 JSON 对象")
        return c
    size = len(json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
    if size > MAX_BYTES:
        c.add("", "too_large", f"清单 {size} 字节,超过 {MAX_BYTES}")
    _schema(c, manifest)
    agreed = negotiate(supported or ["1.0"], manifest.get("protocol") or {})
    major = version_tuple(agreed)[0] if agreed else 1
    if (
        "events.subscribe" in (manifest.get("scopes") or [])
        and agreed
        and version_tuple(agreed) < (1, 1)
    ):
        c.add("/scopes", "scope_dependency", "events.subscribe 要求协商版本 ≥ 1.1")
    _rules(c, manifest, mode, major)
    if previous is not None:
        if manifest.get("key") != previous.get("key"):
            c.add("/key", "key_changed", "扩展键不能变")
        if op == "update":
            for key in ("base_url", "web_origin"):
                if (manifest.get(key) or manifest.get("base_url")) != (
                    previous.get(key) or previous.get("base_url")
                ):
                    c.add(f"/{key}", "origin_changed", f"{key} 变了要重新配对")
    return c


def endpoint(manifest: dict[str, Any], name: str, version: str) -> str:
    """回调端点的完整路径(写了用写的,没写用缺省,03 §3.2 第 5 条)。"""
    eps = manifest.get("endpoints") or {}
    major = version_tuple(version)[0]
    return str(eps.get(name) or ENDPOINT_DEFAULTS[name].replace("{M}", str(major)))
