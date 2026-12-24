# 样例主程序桩 zens_stub

《17》§5.1 的「样例主程序桩」:按《03》协议扮演 ZenS 主程序,给数据基座的单元、集成、协议用例与
端到端演练当对端。实现只用标准库(纯 Python Ed25519,`ed25519.py` 按 RFC 8032),报文以
`contract-tests/` v1.0 样例为准——`tests/contract/test_zens_stub_contract.py` 把 zens 侧
140 个用例全部跑过(0 失败 0 未覆盖),这是 17:17-08「桩响应全部通过 contract-tests」的证据。

**只用于测试。** 桩不进任何正式装配路径(17 §5.3、16:SEP-1.8):产品代码不得 import
`tests.*`,正式编排里不得出现 `/_stub/`;架构守卫 `test-facility` 带反例守着这条线
(`server/tests/arch/guards.py`)。本目录在 16:SEP-1.8 复制检测范围内(P1-20 执行)。

## 用法

进程内(单元测试、契约适配器;不碰套接字):

```python
from tests.stubs.zens_stub import Request, StubConfig, ZensStub, default_seed, ids
from tests.support.clock import FrozenClock

stub = ZensStub(FrozenClock(), StubConfig(), transport=my_fake_extension)
stub.load(default_seed())
resp = stub.handle(Request.build("GET", "/api/v1/oauth/jwks", {}, None, "10.0.0.1"))
stub.control(Request.build("POST", "/_stub/faults", {}, {"route": "records", "kind": "timeout"}))
```

`transport` 是有 `send(method, url, headers, body, timeout) -> caller.Reply` 的对象;缺省用
urllib 真外呼(不跟随重定向)。契约场景里的 `tests/contract/stub_scenarios.FakeExtension`
是现成的进程内假扩展,`Scenario` 一行装好「测试租户 + 已配对登记 + 安装」。

独立进程(联调、live 用例、演练):

```bash
cd server && .venv/bin/python -m tests.stubs.zens_stub --api-port 8790 --control-port 8791 \
    [--seed seed.json] [--extend .data/eval/stub/extend.json] [--mode saas] [--timezone Asia/Shanghai]
# 第一行输出 {"api": "http://127.0.0.1:8790", "control": "http://127.0.0.1:8791"}
```

Python 里起监听用 `tests.stubs.zens_stub.server.serve(stub)`,返回 `StubServer`
(`api_url`、`control_url`、`close()`)。控制监听**只绑 127.0.0.1**,传别的地址直接 `ValueError`;
API 监听上请求 `/_stub/*` 一律 404(与真主程序一致)。

## 缺省装载(`seeds.default_seed()`)

《07》附录 A.1 的主体加双租户(17 §6):

| 编号(`ids()` 取) | 内容 |
|---|---|
| `T1`「测试租户一」 | 部门 `D_EAST`(含 `D_EAST_SH`、`D_EAST_HZ`)、`D_NORTH`;成员 U、U3(华东,member+sales,可见工单 {R1,R2})、U2(华北,可见 {R3})、管理员 A(不受限);工单 R1「泵坏了」open、R2「阀门」done、R3「电机」open;设备维修对象 equipment / spare_part / supplier / department(识别键分别为 code、part_no、supplier_code、dept_code,全员不受限) |
| `T2`「测试租户二」 | 一个部门、一名成员 `T2_U`;同样四个维修对象 |

编号由 `state.stable_id(...)`(uuid5)生成,同名同 id。eval 档主程序侧记录(设备、工单……)由数据
生成器 `--load stub` 产出装载块(`extend`),经 `--extend` 或 `/_stub/load`(`replace: false`)追加。

## 装载格式(`/_stub/load` 的请求体、`--seed` 文件)

```jsonc
{
  "replace": true,                       // 缺省 true:清空后装载;false = 追加
  "tenants": [{
    "id": "<uuid>", "name": "…", "status": "active", "authz_version": 1,
    "departments": [{"id","parent_id","name","code","sort","leader_id"?}],
    "roles": [{"key","name","builtin","description","features"}],
    "ontology_manage_roles": ["admin"],
    "members": [{"id","name","email","status"?,"identity"?,"department_id","roles",
                 "kind"?: "member|service","password_changed_at"?}],
    "ontology": {"seq": 1, "at": "<ts>", "doc": {"format":1,"groups":[],"object_types":[],
                 "link_types":[],"terms":[],"metrics":[]}},
    "objects": {"<key>": {"properties": [...], "identity": [...], "identity_paused": false,
                "unique": [...], "paused_unique": [...], "title_property": "name",
                "links": {"<link>": {"target": "<key>"}}}},
    "records": {"<key>": [{"id","data":{…},"created_by","created_at"?,"updated_at"?,"version"?,
                "updated_by"?,"links"?}]},
    "deletes": {"<key>": [{"id","at"}]},
    "visibility": {"<user_id>|*": {"<key>": {"view": true, "unrestricted": false, "ids": [...],
                   "hidden_properties": [...], "edit_ids": null, "synthetic_count": 0}}},
    "service_perms": {"<key>": {"view": true, "create": true, "edit": true,
                      "forbidden_fields": [...]}}
  }],
  "extend": [{"tenant_id": "<uuid>", "objects": {…}, "records": {…}, "visibility": {…},
              "service_perms": {…}, "ontology_doc"?: {…}}],
  "clients": [{"id","tenant_id","manifest":{…},"secret","allowed_scopes","private_network",
               "installations": [{"id","tenant_id","granted_scopes","service_account":{"id"}}]}],
  "current_user": {"tenant_id": "<uuid>", "user_id": "<uuid>"}   // 授权页的「当前登录用户」
}
```

可见集合的解析顺序:服务账号看 `service_perms`;`identity: owner` 不受限;否则取
`(用户, 对象)`,再退到 `("*", 对象)`,都没有 = 不可见。

## 控制接口(只在控制监听上)

| 方法 路径 | 作用 |
|---|---|
| `POST /_stub/load`、`POST /_stub/reset`、`GET /_stub/state` | 装载;复位为缺省装载并清空故障、记录、限流;查看摘要 |
| `POST /_stub/pairing-codes` | 生成配对码 `{tenant_id, scopes, private_network, code?, client_id?}` |
| `POST /_stub/current-user` | 设授权页的当前登录用户 |
| `POST /_stub/config` | 改时区、`supported` 协议版本、`mode`、`secret_key_configured`、`secret_grace_seconds`、各外呼超时 |
| `POST /_stub/tenants/{tid}/authz-version/bump` | 权限版本加一 |
| `POST /_stub/tenants/{tid}` | 停用租户、改名 |
| `POST /_stub/tenants/{tid}/members/{uid}` | 停用成员、改部门或角色、`password_changed_at: "now"` |
| `POST /_stub/tenants/{tid}/objects/{key}` | 识别方式暂停(`identity_paused`)、改唯一属性 |
| `POST /_stub/installations/{iid}`、`POST /_stub/clients/{cid}` | 吊销安装、改授予范围;停用或吊销登记 |
| `POST /_stub/clients/{cid}/install` | 平台级登记启用到某租户 |
| `POST /_stub/keys/rotate` | 轮换主程序签名密钥(JWKS 同时发布新旧) |
| `POST /_stub/visibility` | 改某用户在某对象上的可见集合;`synthetic_count: 20001` 造大可见集合(07:E-93) |
| `POST /_stub/records/delete` | 删记录(进入变更流的 delete) |
| `POST /_stub/clock` | `token_offset_seconds`:签发令牌时刻的偏移(可为负) |
| `POST/GET/DELETE /_stub/faults` | 故障注入:`{route, kind: timeout\|status\|rate_limit\|slow, status, seconds, retry_after, remaining}`;`route` 为路由名或 `*` |
| `GET/DELETE /_stub/requests` | 请求记录:`seq, at, method, path, route, client_ip, batch_size, retry_after_respected, status` |
| `GET /_stub/outbound` | 桩主动外呼的记录(令牌只记解出的头与声明,不记原文)与收到的 tools/changed |
| `GET /_stub/inbox` | 扩展投进来的站内通知(03 §11):每个收件人一条 `tenant_id, user_id, kind, source_key, installation_id, title, body, entry, path, at`;装载(replace)与复位时清空 |
| `POST /_stub/tokens` | 签发任意令牌:`kind: sa\|user\|id\|call`,可改 `header`、`claims`、`remove`、`lifetime`、`flip_signature_byte` |
| `POST /_stub/proposals/expire` | 把变更单到期时刻拨到现在 |
| `POST /_stub/launch` | 菜单启动地址(`initiate_login_uri?iss&client_id&target_link_uri`) |
| `POST /_stub/calls/{catalog,tool,confirm,poll,cancel,health}` | 主动调用:拉目录、调工具、确认执行、重查、取消、健康检查 |

路由名(故障注入、请求记录用):`pair` `manifest_update` `secret_rotate` `installations` `token`
`jwks` `userinfo` `authorize` `tools_changed` `org_snapshot` `org_version` `ontology`
`ontology_version` `records` `changes` `authz_visible` `upsert` `notifications`;不认识的路径记为 `unknown`。

故障语义:`timeout` = 睡 `seconds`(缺省 30)后断开、不回应;`status` = 回 `status`(503 →
`service_unavailable`,其它 → `internal_error`);`rate_limit` = 429 + `Retry-After`;`slow` = 先睡
`seconds` 再正常处理。同一来源 IP 在 429 后的下一次同路由请求记 `retry_after_respected`。

## 已知差异(与真主程序)

- **单进程内存状态**:限流、熔断、在途计数都在进程内;多实例部署的分布式限流不模拟。
- **授权页是模拟的**:`GET /oauth/authorize` 不渲染登录页,直接以 `current_user` 身份同意并 302;
  没设当前用户时回 401 `unauthorized`(真主程序会跳登录页)。
- **业务授权不模拟**:可见集合、可编辑集合来自装载数据,不按角色、部门规则计算(03 §2.4 第 9 步
  授权与套餐检查不实现)。
- **records 列表不支持 `filter`**:带 `filter` 回 400(主程序契约§4.4 的过滤表达式不实现)。
- 【假设】records 列表 `limit` 缺省 50、范围 1–200(03 §7.3 未写缺省值)。
- 【假设】本体文档裁剪按 `object_types[].key`、`properties[].key`、`link_types[].source/target`
  的键名(主程序契约§4.9.1 的完整结构由主程序维护,桩只认这些键)。
- **站内通知(03 §11,期三)只实现投递接口**:`POST /api/v1/open/notifications` 的形状、字段规则、收件人解析
  (含下级部门;停用成员、服务账号不收)、去重与每安装每分钟 60 次限流;收件箱读取(`app` 键)与
  `ext_access_log` 留痕不实现,投递结果经 `/_stub/inbox` 查。桩成员没有「外部用户」一类,03 §11.8 的
  「外部用户不收」不模拟。
- **四期端点不实现**:事件订阅(03 §12)不在桩里。
- **没有自动重查调度**:执行回应 running 后不自动轮询,由用例调 `/_stub/calls/poll`。
- 【假设】外呼连接失败(拒绝连接)在配对探活里按 `timeout` 报(03 §4.3 只列 timeout/denied/
  http_status/bad_body)。
- 【假设】工具结果归一化后没有表格时省略 `table` 键。
- 【假设】取消回调的 `Idempotency-Key` 用变更单 id(与执行回调一致)。
- 【假设】ExtClient 认证失败限流(03 §2.7「每 IP 20 次/分钟,只数认证失败的请求」)只拦认证失败的
  请求:超额后失败的请求回 429,口令正确的请求照常通过。
