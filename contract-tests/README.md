# 扩展接口协议样例集

主程序(ZenS)与扩展之间每一种报文的**形状与取值约定**的样例:谁发、发什么字段、什么状态码、什么请求头、错误长什么样。两侧各自实现协议,共用这一份样例,任何一侧改了另一侧不知道的东西,都会在各自的本机闸门上变红,而不是等到联调。不测业务逻辑。

- 样例只是协议条文的一个实例;字段与取值以协议规范为准,`cases.json` 每个用例的 `doc` 写着依据的小节。
- 扩展键一律 `sample`,工具名用中立名(`lookup_items`、`propose_change`),人名、租户名、地址用明显的测试值(`测试租户`、`测试成员甲`、`member-a@example.com`、`ext.example.com`)。
- **不放密钥**:没有任何私钥,也没有签好的令牌。令牌类样例只给 JOSE 头与载荷的 JSON;需要签名的用例在测试开始时现生成 Ed25519 钥匙对、现签现验。`lint` 会拒绝带私钥分量的 JWK、PEM 私钥与形似已签令牌的字面量。
- 只用 Python 标准库(3.10+),不装任何依赖;两侧都能离线运行。

## 目录

```text
README.md              本文件
VERSION                样例集版本 MAJOR.MINOR.PATCH(前两位 = 协议版本,PATCH = 样例修订序号)
MANIFEST.sha256        除自身外全部文件的 SHA-256(副本完整性的依据)
cases.json             用例索引
v1.0/                  协议 1.0 的样例(registry identity open-read record-upsert mcp actions health errors headers notify)
tools/validate.py      运行器与检查命令(结构检查、摘要清单、比较、实例化、按一方身份跑全部用例、自测)
tools/matcher.py       匹配器核心(validate.py 与 check_compat.py 共用)
tools/matcher-vectors.json  匹配器自测向量:两侧的匹配器实现必须给出相同结论与相同的不匹配路径
tools/export.py        导出副本
tools/check_compat.py  同一 MAJOR 内只加不改检查
```

## 命令

```sh
python3 tools/validate.py --self-test            # 匹配器向量 + 结构检查 + 摘要清单 + 运行器自检
python3 tools/validate.py manifest               # 重算摘要清单并与 MANIFEST.sha256 比较(副本的完整性校验)
python3 tools/validate.py lint                   # 只做结构检查
python3 tools/validate.py run --side zens --adapter my_adapter.py [--role producer|consumer|both] [--phase N]
python3 tools/validate.py match SAMPLE ACTUAL [--mode consumer] [--unordered PTR] [--optional PTR]
python3 tools/validate.py instantiate SAMPLE     # 打印样例实例化后的报文
python3 tools/check_compat.py --self-test
python3 tools/check_compat.py                    # git 里 HEAD 的样例集 → 工作区;另做相邻 MINOR 目录比较
python3 tools/check_compat.py OLD NEW            # 比两个样例集根目录
python3 tools/export.py --dest DIR [--replace]   # 导出副本;--self-test 自测
```

退出码一律:0 通过;1 有失败;2 用法或环境错误。`run` 里适配器没有实现的用例记为「未覆盖」,同样让退出码为 1。

## `cases.json`

顶层 `{"schema": "contract-cases/1", "protocol": "1.0", "cases": [...]}`,`protocol` 必须等于 `VERSION` 的前两位。每个用例:

| 键 | 必有 | 含义 |
|---|---|---|
| `id` | 是 | 唯一编号,如 `registry.pair.request` |
| `files` | 是 | 样例文件(相对本目录) |
| `direction` | 是 | `extension->zens`、`zens->extension`、`browser`(浏览器跳转、页面响应头) |
| `endpoint` | 是 | 方法 + 路径;`{base_url}` 等是清单里的值 |
| `http_status` | 是 | 响应的状态码;请求、令牌载荷等为 `null` |
| `headers` | 是 | 报文必带的头:名字 → 正则(整串匹配) |
| `producer` / `consumer` | 是 | `zens`、`extension`;反例与不该产出的报文生产方为 `none` |
| `since` / `phase` | 是 | 协议版本 / 落地期 |
| `strict_request` | 是 | 消费方对未知键必须拒绝的请求(见匹配规则 4),同时给 `strict_reject_code` |
| `generated` | 是 | 运行时生成的变体:`{"type":"pad","key","min_bytes"}` 加一个未知键把体量撑过阈值;`{"type":"repeat","pointer","count","rename","prefix"}` 把数组首项复制成 N 项并改名 |
| `expect_reject` | 是 | 反例:消费方必须拒绝,并给出 `reject_code`;`reject_detail` 是结论里还必须带的细节 |
| `kind` | 否 | `body`(缺省)、`query`(查询参数以 JSON 对象表示)、`jose`(JOSE 头)、`claims`(令牌载荷)、`headers`(样例本身是「头名 → 正则」) |
| `unordered` | 否 | 按多重集合比较的路径(见匹配规则 2) |
| `optional` | 否 | 可以缺席的键的路径(见匹配规则 3);同一 MAJOR 内新增的键必须列在这里 |
| `no_inject` | 否 | 不做未知字段注入的子树:键本身就是数据的开放映射(工具参数、JSON Schema、记录属性);写 `""`(根)= 整份不注入,只用于「拒绝未知键」的请求的反例(见匹配规则 5) |
| `values` | 否 | 实例化时按精确路径给定的值(例如令牌载荷里 `cid` 与 `aud` 末项必须相同、预览的过期时间要落在规定窗口内) |
| `context` | 否 | 消费方判定需要的环境:`now`、`web_origin`、`granted_scopes`、`mode`、`op`、`previous`;`header_examples` 是满足 `headers` 正则的示例值(参考实现与消费方用) |
| `group` / `doc` / `note` | 否 | 分组、协议依据小节、说明 |

路径一律写 JSON Pointer(`/a/b/0`),`*` 段匹配任意一个键或下标,键名里的 `/` 写 `~1`。

## 匹配规则

1. **占位符**。样例里的整个值是下列字符串时按类型匹配,其余值按 JSON 相等匹配(类型与值都相等):

   | 占位符 | 匹配 |
   |---|---|
   | `{{uuid}}` | 小写带连字符的 UUID |
   | `{{ts}}` | RFC 3339 时间,必须带时区(`Z` 或 `±hh:mm`),日期与时刻必须真实存在 |
   | `{{jwt}}` | 三段 base64url,以点分隔 |
   | `{{b64url:N}}` | 恰好 N 个 base64url 字符(不带填充) |
   | `{{kid}}` | `zk_<YYYYMMDD>_<8 位小写十六进制>`,日期真实存在 |
   | `{{ref}}` | `[A-Za-z0-9._:-]{1,128}` |
   | `{{int}}` | 整数字面量(`1.0`、`1e3`、布尔都不算) |
   | `{{str}}` | 任意字符串(可为空) |
   | `{{any}}` | 任意值(包括 `null`),只用于明确与本协议无关的字段;键仍须出现 |

   占位符也可以**嵌在字符串里**,如 `"zcs_{{b64url:43}}"`、`"https://ext.example.com/app/previews/{{ref}}"`:字面部分逐字相等,占位符部分按上表的正则匹配(嵌入时只做正则,不做日期真实性校验);`{{any}}` 不能嵌入。

   数字按**精确的十进制数值**比较:`1` 等于 `1.0` 与 `1e0`,`0.1` 不等于 `0.10000000000000001`,超出双精度的整数也逐位比较;布尔永远不等于数字,`null` 不等于缺席或空串。读 JSON 时对象里有重复的键直接报错。

2. **生产方严格**。生产方产出的报文与样例比,对象的键集合必须完全相同(多一个、少一个都算失败),值按规则 1 比较。数组按顺序逐项比,除非用例的 `unordered` 命中该路径:命中的数组按多重集合比较(找完全匹配,不是贪心),命中的字符串按空格切分后按多重集合比较(用于 `scope` 这类空格分隔的取值)。生产方多出字段也算失败:同一 MAJOR 内可以加可选字段,但必须先改样例。

3. **可选键**。用例的 `optional` 命中的键可以缺席;在场时照常比较。消费方用例会额外喂一次「去掉全部可选键」的报文,结论必须不变。

4. **消费方容忍与未知字段注入**。消费方解析样例(占位符先按确定的示例值实例化)后结论必须符合用例。运行器另外自动做**未知字段注入**:在报文每一层对象里加入键 `x_contract_unknown`(值 `"unknown"`,`no_inject` 命中的子树除外)再喂一次,结论必须不变。**请求严格的例外**:`strict_request` 为真的请求反过来检验,注入后消费方必须拒绝,且错误码等于 `strict_reject_code`。

5. **反例**。`expect_reject` 的样例,消费方必须拒绝,结论码等于 `reject_code`;`reject_detail` 的每个键在结论的 `detail` 里:实际值是数组时须包含期望值,否则须相等。反例注入未知字段后同样必须以相同原因拒绝。例外:「拒绝未知键」的请求(同一接口的正例标了 `strict_request`)的反例标 `no_inject: [""]`、整份不注入——注入后消费方会先以 `strict_reject_code` 拒绝,反例要检验的那条字段规则轮不到;未知键由正例的请求严格例外检验。

6. **请求头与状态码**。`headers` 列出的名字必须出现(名字不区分大小写),值按给出的正则**整串**匹配;实际多出的头不管。正则只许用 RE2 与 Python 共有的写法(没有前后瞻、反向引用、`\A`、`\Z`)。`http_status` 必须相等。

7. **不比字节**。比的是解析后的 JSON,键顺序、空白不算差异。

**不匹配的报告**:匹配器返回不匹配路径的集合(排序):缺键、多键报键的路径;类型、取值、占位符不符报该值的路径;数组长度不符或多重集合配不上报数组的路径;根为空串。两侧的匹配器实现对 `tools/matcher-vectors.json` 的每条向量都必须给出相同的结论与相同的路径集合(请求头向量比的是小写头名集合)。

## 适配器约定(`run`)

`--adapter` 指向一个 Python 文件,定义下面两个函数中的一个或两个;没定义或抛 `NotImplementedError` 的用例记为「未覆盖」:

```python
def produce(case: dict, file: str) -> dict:
    """驱动本方实现产出该用例的报文:{"status": int|None, "headers": {..}, "body": <JSON>}。
    kind = headers 的用例只看 headers。令牌载荷用例:现签后解码,body 放载荷(jose 用例放 JOSE 头)。"""

def consume(case: dict, file: str, msg: dict) -> dict:
    """把 msg(status、headers、body)喂给本方实现,返回结论:
    {"accepted": bool, "code": str | None, "detail": {..}}。"""
```

`case` 是 `cases.json` 里的用例(可选键已补缺省值)。另一种语言的实现可以不用这个运行器,直接读 `cases.json` 与样例、按上面的规则自己实现,但必须先通过 `matcher-vectors.json`。

## 只加不改(`check_compat.py`)

同一 MAJOR 内,新样例相对旧样例只允许:新增文件与用例;对象里新增键(必须在新用例的 `optional` 里);标量数组(枚举取值)追加取值且旧取值按原顺序保留。其余一律报错:删文件、删用例、删键、改键名、改类型、改值、占位符收紧或改动、对象数组改长度、用例的协议字段(方向、端点、状态码、头、生产与消费方、严格例外、反例、比较规则等)改变、`optional` 删项、`VERSION` 倒退、样例有改动而 `VERSION` 没升。MAJOR 不同不比。

## 导出与副本

`tools/export.py --dest DIR` 先校验本样例集(结构检查 + 摘要清单),再把 `MANIFEST.sha256` 列出的文件原样复制过去,最后在副本上重算摘要清单。副本只有样例集自身的文件,不含来源仓库的地址或名字;使用方凭 `VERSION` 判断版本,凭 `python3 tools/validate.py manifest`(或自己的等价实现)判断有没有被改过——任何一个字节变化都会报出。`DIR` 不为空时只能用 `--replace` 覆盖上一次导出的副本。

## 变更

- 改协议 → 先改协议规范并经两侧负责人同意,再改样例;只改样例(笔误、补用例)→ 两侧负责人任一同意即可,但另一侧闸门必须过。
- 协议 MINOR 变化 → 新建 `v1.<n>/`,`VERSION` 前两位随之变化,旧目录保留到兼容窗口结束;只改样例 → `VERSION` 的 PATCH 加一。
- 改完跑 `python3 tools/validate.py manifest --write` 重写摘要清单,再跑上面的全部自测与检查。
- 不许改样例迁就实现:某一侧过不了样例,先修实现;只有确认样例与协议不符时才改样例,并在变更说明里写明依据的条款。
