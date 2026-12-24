# 测试夹具(17 §5.5、§6)

只给测试用,不进产品装配路径(架构守卫 `test-facility`,17 §5.3)。

| 目录 | 是什么 | 用在 |
|---|---|---|
| `maintenance/` | 设备维保数据生成器、冻结词典、四档校验和(见该目录 README) | 17 §6、《10》§5.1 |
| `mock_apis/` | 认证与分页夹具 `AuthPagingFixture`;三个模拟系统 `eam`、`erp`、`mes`(各带 `openapi.json` 与自由文本 `guide.md`) | 06:C-19–C-26、《10》智能接入评测 |
| `dns/` | DNS 重绑定夹具:`RebindingResolver`(`getaddrinfo` 替身)与 UDP 名字服务器 `DNSServer` | 06:C-47 |
| `customer_system/` | 客户系统写回桩:订单读写、「15 秒才成功」「40 秒无响应」「预览后被他人改状态」、幂等键 | 11:11-21、11-22 |
| `httpkit.py` | 上面几个夹具共用的 HTTP 外壳:`Request`、`Response`、`FixtureServer`(只绑 127.0.0.1)、`RequestLog` | — |

## 用法

单元测试直接调夹具的 `handle(Request)`(单元层禁网);集成与 live 用例挂到真监听:

```python
from tests.fixtures.httpkit import FixtureServer
from tests.fixtures.mock_apis import AuthPagingFixture

fx = AuthPagingFixture()  # 凭证现生成:fx.creds.api_key、.bearer、.client_id …
with FixtureServer(fx) as srv:  # srv.url == "http://127.0.0.1:<端口>"
    spec = {
        "base_url": srv.url,
        "auth": {"type": "api_key", "in": "header", "name": "X-Api-Key", "secret": "k"},
    }
    ...  # 断言 fx.log.entries / fx.hits("retry_after:<key>")
```

- 分页:`/page/<none|offset|page|cursor|next_url|link_header>/items?total=N`(参数名 offset/limit、page/size、
  cursor/limit、after/limit;`cursor`、`page`、`offset` 也接受 POST 体);坏分页 `cursor_loop`、`next_url_foreign`、
  `link_foreign`。下一页地址按请求的 Host 头拼,保留其他查询参数。
- 认证:`/auth/<none|api_key_header|api_key_query|bearer|basic|oauth2>/items`;令牌端点 `POST /oauth/token`(RFC 6749
  客户端凭据,表单或 Basic 客户端认证)与 `GET /open/auth/token?appKey=&appSecret=`(令牌在 `$.data.accessToken`);
  `fx.issuer.revoke_tokens()` 让已发令牌失效,`fx.issuer.issued` 数换了几次令牌;令牌过期按注入时钟。
- 错误:`/errors/business`(200 + code 1)、`retry_after`、`write_timeout`、`huge`、`gzip_bomb`、`not_json`、
  `status/<码>`、`slow`;`/echo` 回显收到的请求(不含 Authorization 原文)。
- 模拟系统:`mock_apis.build("eam" | "erp" | "mes")`;凭证在 `system.creds`(eam 用 `api_key`,erp 用
  `client_id`/`client_secret` 作 appKey/appSecret,mes 用 `bearer` 与 `basic_password`,Basic 用户名 `mes_reader`)。
- DNS:`r = dns.RebindingResolver(); r.rebind("api.vendor.test")`,再 `monkeypatch.setattr(被测模块.socket,
  "getaddrinfo", r.getaddrinfo)`,或起 `dns.DNSServer(r)` 把名字服务器指到 `server.address`。缺省「公网」地址
  `93.184.215.14` 只是一个全球可路由的地址值:断言「只连第一次判定的地址」请在传输层截住,不要真的连出去。
- 客户系统:`cs = CustomerSystem(); cs.behave("slow_success", "SO-1001")`(缺省 15 秒;`seconds=` 可改小自测)、
  `cs.behave("no_response", "SO-1002")`(缺省 40 秒)、`cs.change_status("SO-1003", "已关闭")`、
  `cs.write_calls("SO-1001")`。

## 已知差异与【假设】

- 夹具的端点路径、参数名与错误体是本包定的(06 只规定连接器侧的规格与判定);后续包的用例照这里写。
- 「四种认证」按 API Key、OAuth2(应用键变体)、Bearer、Basic 分到三个系统;「四种分页」按页码、偏移、游标、
  链接(体内 next 与 `Link` 头各一个)分配(《10》§5.1 未指定分配方式)。
- 客户系统写回桩只有 Python 控制接口,没有 HTTP 控制面;需要跨进程控制时再加,并照样只听回环。
