"""契约适配器用的场景:按样例里的字面值装载一个桩,再配一个进程内的假扩展(17 §5.1 保真第 1 条)。

样例的字面值(租户名「测试租户」、成员「测试成员甲」、对象 `sample_item`、条目 `IT-0001` 等)是桩必须
真实产出的内容,所以这里装载与之对应的数据,然后走桩的真实接口拿报文——不拼报文。
"""

from __future__ import annotations

import base64
import copy
import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from tests.stubs.zens_stub import Request, Response, StubConfig, ZensStub, caller, registry
from tests.stubs.zens_stub.state import stable_id
from tests.support.clock import FrozenClock

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "contract-tests"))
NOW = datetime(
    2027, 1, 5, 2, 0, 0, tzinfo=UTC
)  # = 2027-01-05T10:00:00+08:00,预览用例的 context.now
CLIENT_ID = "0b6f9a0e-3c1d-4e2a-9b7c-5d4e3f2a1b0c"
SECRET = "zcs_contract_secret_value_for_tests_only_000"  # noqa: S105 - 测试用假密钥
TENANT = stable_id("contract", "tenant")
A = stable_id("contract", "member-a")
B = stable_id("contract", "member-b")
DEPT = stable_id("contract", "dept")
INSTALLATION = stable_id("contract", "installation")
SERVICE = stable_id("contract", "service-account")
ALL_SCOPES = [
    "openid",
    "org.read",
    "ontology.read",
    "records.read",
    "records.write",
    "authz.check",
    "agent.tools",
    "agent.actions",
    "app.menu",
]


def sample(rel: str) -> Any:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return json.load(fh)


def manifest() -> dict[str, Any]:
    man: dict[str, Any] = copy.deepcopy(sample("v1.0/registry/manifest-sample.json"))
    return man


def item(code: str, name: str, at: datetime, rid: str | None = None) -> dict[str, Any]:
    return {
        "id": rid or stable_id("contract", "item", code),
        "data": {"code": code, "name": name},
        "created_by": A,
        "created_at": at.isoformat(),
        "updated_at": at.isoformat(),
    }


def item_id(code: str) -> str:
    return stable_id("contract", "item", code)


def tenant_seed(snapshot_roles: bool = False) -> dict[str, Any]:
    """「测试租户」:成员甲(管理员身份)、成员乙(停用);对象 sample_item 与 owner。"""
    roles = [
        {
            "key": "member",
            "name": "成员",
            "builtin": "member",
            "description": "预置成员",
            "features": [],
        },
        {
            "key": "sample_reader",
            "name": "样例只读",
            "builtin": None,
            "description": "",
            "features": [],
        },
    ]
    a_roles = ["sample_reader"]
    if not snapshot_roles:
        roles.insert(
            0,
            {
                "key": "admin",
                "name": "管理员",
                "builtin": "admin",
                "description": "",
                "features": [],
            },
        )
        a_roles = ["admin", "sample_reader"]
    early = NOW - timedelta(days=3)
    return {
        "id": TENANT,
        "name": "测试租户",
        "departments": [
            {
                "id": DEPT,
                "parent_id": None,
                "name": "测试部门",
                "code": "TEST-01",
                "leader_id": A,
                "sort": 0,
            }
        ],
        "roles": roles,
        "ontology_manage_roles": [],
        "members": [
            {
                "id": A,
                "name": "测试成员甲",
                "email": "member-a@example.com",
                "identity": "admin",
                "department_id": DEPT,
                "roles": a_roles,
            },
            {"id": B, "name": "测试成员乙", "email": "member-b@example.com", "status": "disabled"},
        ],
        "ontology": {"seq": 3, "at": early.isoformat()},
        "objects": {
            "sample_item": {
                "properties": ["code", "name", "internal_note"],
                "identity": ["code"],
                "unique": ["code"],
                "title_property": "name",
                "links": {"item_owner": {"target": "owner"}},
            },
            "owner": {
                "properties": ["owner_code", "name"],
                "identity": ["owner_code"],
                "unique": ["owner_code"],
            },
        },
        "records": {
            "owner": [
                {
                    "id": stable_id("contract", "owner"),
                    "data": {"owner_code": "OW-88", "name": "负责人"},
                    "created_by": A,
                }
            ]
        },
        "service_perms": {"sample_item": {"forbidden_fields": ["internal_note"]}, "owner": {}},
    }


def client_seed(granted: list[str] | None = None) -> dict[str, Any]:
    return {
        "id": CLIENT_ID,
        "tenant_id": TENANT,
        "manifest": manifest(),
        "secret": SECRET,
        "allowed_scopes": ALL_SCOPES,
        "private_network": True,
        "installations": [
            {
                "id": INSTALLATION,
                "tenant_id": TENANT,
                "granted_scopes": granted if granted is not None else ALL_SCOPES,
                "service_account": {"id": SERVICE},
            }
        ],
    }


# ---------------------------------------------------------------- 假扩展(进程内传输)


class FakeExtension:
    """按端点给出预置回应;JSON-RPC 回应的 id 换成请求里的 id(真扩展须原样带回,03 §13.2)。"""

    def __init__(self) -> None:
        self.replies: dict[str, Any] = {
            "health": (
                200,
                {
                    "status": "ok",
                    "version": "0.3.0",
                    "protocol": {"min": "1.0", "max": "1.0"},
                    "time": NOW.isoformat(),
                },
            ),
            "initialize": (200, sample("v1.0/mcp/initialize-response.json")),
            "tools/list": (200, sample("v1.0/mcp/tools-list-response.json")),
            "tools/call": (200, sample("v1.0/mcp/tools-call-result-text.json")),
            "execute": (
                200,
                {
                    "status": "succeeded",
                    "summary": "已执行",
                    "affected_rows": 1,
                    "completed_at": NOW.isoformat(),
                },
            ),
            "cancel": (200, {"status": "cancelled"}),
        }
        self.headers: dict[str, dict[str, str]] = {}
        self.requests: list[dict[str, Any]] = []

    def send(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> caller.Reply:
        payload = json.loads(body) if body else None
        name = _endpoint(url, payload)
        self.requests.append({"name": name, "headers": dict(headers), "body": payload, "url": url})
        status, reply = self.replies[name]
        reply = copy.deepcopy(reply)
        if (
            isinstance(reply, dict)
            and isinstance(payload, dict)
            and "jsonrpc" in reply
            and reply.get("id") is not None
        ):
            reply["id"] = payload["id"]
        extra = self.headers.get(
            name, {"X-Request-ID": "req-fake", "Content-Type": "application/json; charset=utf-8"}
        )
        if isinstance(reply, bytes):  # 原样字节:造「不是 JSON」的回应
            raw = reply
        else:
            raw = b"" if reply is None else json.dumps(reply, ensure_ascii=False).encode("utf-8")
        return caller.Reply(status, dict(extra), raw)

    def last(self, name: str) -> dict[str, Any]:
        return [r for r in self.requests if r["name"] == name][-1]


def _endpoint(url: str, payload: Any) -> str:
    if url.endswith("/health"):
        return "health"
    if url.endswith("/execute"):
        return "execute"
    if url.endswith("/cancel"):
        return "cancel"
    return str(payload.get("method"))


# ---------------------------------------------------------------- 场景


class Scenario:
    def __init__(
        self,
        mode: str = "single_tenant",
        granted: list[str] | None = None,
        snapshot_roles: bool = False,
        paired: bool = True,
    ) -> None:
        self.ext = FakeExtension()
        self.stub = ZensStub(FrozenClock(NOW), StubConfig(mode=mode), transport=self.ext)
        seed: dict[str, Any] = {
            "tenants": [tenant_seed(snapshot_roles)],
            "current_user": {"tenant_id": TENANT, "user_id": A},
        }
        if paired:
            seed["clients"] = [client_seed(granted)]
        self.stub.load(seed)

    # ---- 请求
    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        headers: dict[str, str] | None = None,
        ip: str = "10.1.1.1",
    ) -> Response:
        return self.stub.handle(Request.build(method, path, headers or {}, body, ip))

    def basic(self, client_id: str = CLIENT_ID, secret: str = SECRET) -> dict[str, str]:
        raw = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
        return {"Authorization": f"Basic {raw}"}

    def bearer(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def sa_token(self, scope: str | None = None) -> str:
        body: dict[str, Any] = {"grant_type": "client_credentials", "tenant_id": TENANT}
        if scope is not None:
            body["scope"] = scope
        resp = self.call("POST", "/api/v1/oauth/token", body, self.basic())
        assert resp.status == 200, resp.body
        return str(resp.body["access_token"])

    def sso(self, scope: str = "openid records.read") -> Response:
        verifier = "v" * 43
        challenge = (
            base64.urlsafe_b64encode(__import__("hashlib").sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        q = {
            "response_type": "code",
            "client_id": CLIENT_ID,
            "redirect_uri": "https://ext.example.com/sso/callback",
            "scope": scope,
            "state": "st-1",
            "nonce": "nonce-1",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        loc = self.authorize(q).headers["Location"]
        code = dict(_query(loc))["code"]
        body = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": q["redirect_uri"],
            "code_verifier": verifier,
        }
        return self.call("POST", "/api/v1/oauth/token", body, self.basic())

    def authorize(self, query: dict[str, str]) -> Response:
        from urllib.parse import urlencode

        return self.call("GET", "/oauth/authorize?" + urlencode(query))

    def pairing(self, **kw: Any) -> str:
        raw = {"tenant_id": TENANT, "private_network": True, "scopes": ALL_SCOPES, **kw}
        return str(registry.create_pairing(self.stub, raw)["pairing_code"])

    def catalog(self) -> dict[str, Any]:
        return caller.pull_catalog(self.stub, INSTALLATION)

    def proposal(self) -> str:
        """拉目录后调 proposal 级工具,得到一张待确认的变更单。"""
        self.catalog()
        preview = copy.deepcopy(sample("v1.0/actions/preview-valid.json"))
        meta = preview["result"]["_meta"]["zens/preview"]
        meta.update(
            ref="run_contract_0001",
            summary="把条目 IT-0012 改为停用",
            expires_at=(NOW + timedelta(minutes=20)).isoformat(),
        )
        meta["detail_url"] = "https://ext.example.com/app/previews/run_contract_0001"
        preview["result"]["content"][0]["text"] = "已生成预览"
        self.ext.replies["tools/call"] = (200, preview)
        out = caller.call_tool(
            self.stub,
            INSTALLATION,
            A,
            "propose_change",
            {"item_code": "IT-0012", "new_status": "停用"},
        )
        return str(out["proposal"]["proposal_id"])


def notify_scenario() -> Scenario:
    """站内通知场景(03 §11):安装另批准了 notify.send,清单也申请了它(样例清单 manifest-sample
    没有这个范围,期三的范围不改期零样例)。"""
    s = Scenario(granted=[*ALL_SCOPES, "notify.send"])
    man = s.stub.clients[CLIENT_ID].manifest
    assert man is not None
    man["scopes"].append("notify.send")
    return s


def notify_request() -> dict[str, Any]:
    """notify/notification-request.json,占位符换成场景里真实存在的成员与部门。"""
    body: dict[str, Any] = copy.deepcopy(sample("v1.0/notify/notification-request.json"))
    body["recipients"]["user_ids"] = [A]
    body["recipients"]["departments"] = [DEPT]
    return body


def _query(url: str) -> list[tuple[str, str]]:
    from urllib.parse import parse_qsl, urlsplit

    return parse_qsl(urlsplit(url).query, keep_blank_values=True)


def query_of(url: str) -> dict[str, str]:
    return dict(_query(url))
