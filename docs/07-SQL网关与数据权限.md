# 07 SQL 网关与数据权限

> 本文是数据基座「谁能看什么数据」与「一条 SQL 怎么被安全执行」的施工规范:权限模型(主体、功能点、资源与动作、授权、行过滤、随本体可见、用户属性、列规则与脱敏、合并、元权限、缓存、权限体检),SQL 网关流水线(解析、语法白名单、名称解析、授权、改写、路由、限额、执行、错误归一、审计、返回形状、错误码),以及越权与逃逸有限用例集。
>
> 基线是《02-总体架构》(第 2、7、9、10、12 节);本文与 02 冲突时以 02 为准,本文发现的 02 问题记在文末附录 B。权限的「主体来源」与「口径参照」是主程序现行权限体系,引用写作「主程序契约§N.M」(ZenS 仓库 `docs/tech/接口与数据契约/`)或「ZenS 仓库 `path:行号`」。
>
> 读者:施工智能体、研发、验收方。标记:【假设】带理由的取值;【待确认】要别的分册或主程序拍板;【待实测】未经实测的数字与可行性,以《21-技术实测报告》回填。
>
> **实测依据**(版本均为 sqlglot 30.40.0、DuckDB 2.0.1,汇总进《21》):「V1」= `research/poc/v1-rewrite/`(网关改写,181/181 通过);「V2」= `research/poc/v2-lockdown/`(引擎锁定,49/49 通过);「V3」= `research/poc/v3-perf/`(资源与性能、联邦下推);「V4」= `research/poc/v4-lake/`(湖仓多租户隔离)。网关的白名单、错误类别、体量上限、内部命名以 V1 `gateway.py` 顶部常量为**唯一来源**,本文与之冲突时以代码常量为准并回改本文;唯一的例外是 §17.8 明列的四处增补(`TIMESTAMPNTZ`、`PercentileCont`、`GenerateSeries`、`AtTimeZone`),它们以 §17.8 为准。V1 代码作为实测证据只在复测时改(《00》§5.1);网关移植进 `server/` 后(P1-09),以产品代码常量为准,且必须与本文一致(`07:D-04` 金标测试守住,《00》§2.2)。标「已探针」的是本文编写时另做的补充小验证(脱敏函数输出、与主程序脱敏值对拍、用 V1 网关跑本文附录用例等)。引擎实例的建立、锁定、缓存与资源细则以《08》§2 为准,本文只写网关必须依赖的结论。

## 0. 一页读懂

1. **执行点唯一**:页面、SQL 控制台、智能体、面板、数据服务接口、指标查询的一切取数都过网关;网关只执行「由 sqlglot 语法树重新生成(去注释、标识符全加引号)」的 SQL,从不把用户原文交给引擎。V1 实测定案的硬约束见 §14.2。
2. **安全只靠两条不变量**:①执行的 SQL 里每个数据集引用都已换成「安全派生表」;②安全派生表只暴露可见列与脱敏表达式,行过滤写在派生表内部。语法白名单、名称解析、列分析负责「挡住逃逸」与「错误一致」,引擎锁定是第二道墙。
3. **主体来自主程序**:成员、部门、角色、绑定、权限版本号全部经主程序「开放读取」读组织快照;数据基座不自建人员与角色,只存「把数据基座资源授给主程序主体」的授权、自己的功能点授予与用户属性。
4. **外部用户暂不支持**:主程序外部用户到不了数据基座任何入口,代表用户令牌也只签给成员(理由见 §2.2;02 §7 已同口径)。
5. **授权是加法**:主体(角色/部门/部门及下级/成员/全员/应用)× 资源 × 动作(discover ⊂ query ⊂ export;write、manage 各自只含 discover)× 行过滤 × 列规则 × 渠道 × 生效期;没有任何授权 = 不存在。
6. **合并与主程序一致**:持有该动作的各授权,行过滤取「或」、列规则取最宽(可见 > 脱敏 > 隐藏);例外是智能体渠道按敏感级封顶,机密列对智能体永不出现。
7. **变量取不到值 = 该授权不给行**(与主程序口径一致,ZenS 仓库 `backend/internal/authz/scope.go:280`),从不因缺值放宽。
8. **随本体可见**以服务账号调主程序 `POST /open/authz/visible`(list 模式)取该用户的可见编号集合实现,集合超上限显式报错,不静默截断、不自己复制主程序的范围算法。
9. **元权限对齐主程序**:不能给自己授权、授出不超过自己所持、带行过滤的授出只有「不限行」的人能做;改敏感级、改用户属性、建模同样纳入防提权。
10. **集外语法默认拒绝**:白名单(以 V1 `gateway.py` 常量为准)之外的节点、函数、语句一律拒绝;附录 A 的有限用例集与 V1 的 181 条用例全过,即达成 02 §10 的安全目标。

## 1. 名词与约定

| 名词 | 标识 | 含义 |
|---|---|---|
| 主体 | `principal` | 发起取数或管理操作的身份:成员、应用、系统(§2) |
| 渠道 | `channel` | `web`(数据基座页面)、`sql`(SQL 控制台)、`agent`(主程序智能体经工具调用)、`dashboard`(面板渲染)、`open_api`(数据服务接口)、`job`(df-worker 内部任务);与 02 §12 一致 |
| 组织快照 | `org snapshot` | 从主程序读来的成员、部门、角色、绑定与权限版本号的本地副本(§2.1) |
| 主程序权限版本 | `authz_version` | 主程序租户级计数,任何权限相关写入加一(主程序契约§3.12.1) |
| 策略版本 | `policy_version` | 数据基座租户级计数,任何影响取数判定的写入同事务加一(§12) |
| 授权 | `grant` | 一条「主体 × 资源 × 动作 × 行过滤 × 列规则 × 渠道 × 生效期」(§5) |
| 决策 | `decision` | 某主体在某渠道对某数据集某动作的合并结果:允许与否、行条件、逐列规则(§10) |
| 安全派生表 | safe derived table | `(SELECT <可见列与脱敏表达式> FROM "库"."模式"."表" AS "__src" WHERE <行条件>) AS <原别名>`(§21) |
| 可见集合 | visible set | 随本体可见用到的「该用户在主程序里能看到的记录编号或识别键值」(§7) |
| 网关内部名 | `__src`、`__cte_<n>`、`__vis_<n>`、`__pull_<n>`、`__df_result_<编号>` | 依次为:派生表里物理表的别名、改名后的 CTE、随本体可见的临时关系、拉取路由的临时关系、`result.<编号>` 展开后的 CTE(前两个与 V1 `gateway.py` 的 `_SRC_ALIAS`、`_CTE_PREFIX` 一致)。用户写前四类名字命中不了任何东西(一段名永不当数据集,用户 CTE 一律改名,§18.2);`__df_` 开头的名字是保留前缀,用户写了直接 400 `reserved_name`(§16) |

- 错误形状、ID、时间沿用 02 §12:`{"error":{"code","message","details"}}`,请求编号放响应头 `X-Request-ID`(每个响应都带,不采信请求头自带的);错误码小写下划线,**同一个 `code` 只对应一个 HTTP 状态**(与主程序契约§1.7.2、§1.7.9 一致)。
- 逻辑标识符(空间、数据集、列、用户属性 key)一律匹配 `^[a-z][a-z0-9_]{0,62}$`;中文名称放在 `label`,不进 SQL。理由:SQL 里只需处理 ASCII 标识符,Unicode 同形字与全角字符天然对不上登记名(§18.2)。
- 本文的表名、字段名是逻辑口径;物理表结构归《05-数据模型》,接口路径与请求体细节归《12-数据基座接口契约》,本文给出权限与网关必须满足的语义。

# 第一部分 权限模型

## 2. 主体

### 2.1 主体来源:组织快照

数据基座不自建人员、部门、角色。主程序是唯一来源,经扩展点 `open-read`(02 §4)以**服务账号**读取,存成本地组织快照。

| 快照内容 | 字段(逻辑) | 用途 |
|---|---|---|
| 成员 | `user_id`、`name`、`email`、`status`(`active`/`disabled`)、`account_role`(`owner`/`admin`/`member`)、`department_id` | 认人、主体匹配、`$user.*` 变量 |
| 部门 | `id`、`parent_id`、`name`、`code` | `department` / `department_tree` 主体、`$user.department_tree`、属性推导 |
| 角色 | `key`、`name`、`builtin` | `role` 主体、`$user.roles` |
| 绑定 | `user_id`、`role_key` | 同上(含预置角色绑定,主程序契约§3.5.2) |
| 版本 | `authz_version`、`synced_at` | 缓存键、陈旧判断 |

规则:

| # | 规则 | 违反或异常时 |
|---|---|---|
| 1 | 只同步 `kind = member` 的用户;外部用户不进快照(§2.2) | — |
| 2 | 同步是整份替换,在 df-postgres 一个事务里完成,读者只看到完整的新版本或旧版本;替换事务开头先取事务级排他咨询锁 `org_sync:<tenant_id>`(05 §1.10),轮询同步与期四事件应用器(《22》§2.5)互斥;版本只增不减:待写入快照的 `authz_version` 不大于库中已有版本时放弃本次替换 | 同步失败保留旧快照,记告警;取锁等待超时按失败处理,下一轮再试 |
| 3 | 触发:①每个活跃租户每 `DF_ORG_POLL_SECONDS`(默认 30,范围 10–300)读一次主程序组织版本号(《03》`GET /open/org/version`;03 要求扩展至少每 15 分钟核对一次,本值远严于此),变了就拉全量;②用户经统一登录进入时强制核对一次;③期四起收到组织类事件(02 §4 `events`)立即拉取 | — |
| 4 | 代表用户令牌可带权限版本号声明 `av`(《03》§2.2,可选);令牌的 `av` > 快照版本时,先同步再判定,最多等 3 秒 | 3 秒内同步不成:503 `org_snapshot_stale` |
| 5 | 快照最近一次成功同步早于 `DF_ORG_MAX_STALE_SECONDS`(默认 600)时,所有**成员主体**的判定失败(应用与系统主体不受影响) | 503 `org_snapshot_stale` |
| 6 | 请求的成员不在快照里,或 `status = disabled` | 401 `unauthorized`,并结束其数据基座会话 |

【假设】轮询 30 秒:主程序改角色到数据基座生效最长约 30 秒(规则 4 落地后为「下一个请求」);这是不引入事件订阅(期四)前的折中,记为已知局限 L5。

### 2.2 主体类型

| 类型 | 标识 | 从哪来 | 权限来源 | 渠道 |
|---|---|---|---|---|
| 成员 `member` | 主程序用户 id | 统一登录建立的数据基座会话 | 匹配到他的授权 + 他所持角色上的功能点;账号身份 `owner` 隐含全部 | `web`、`sql`、`dashboard`(含导出用途) |
| 智能体代表用户 | 提问人的用户 id + 回合编号 | 主程序转发的工具调用,附代表提问人的短期令牌(02 §8.2) | **就是提问人本人**的授权,渠道记 `agent`,再按敏感级封顶(§9.4);主程序侧另有「智能体版本勾选的工具」一道 | `agent` |
| 应用 `app` | 数据基座应用 id | `/open/v1` 的应用凭证 | 只认 `subject_type = app` 的授权;不持功能点;没有 `$user.*` 变量 | `open_api` |
| 系统 `system` | 固定值 `system` | df-worker 内部任务 | 不经授权判定;只能在流水线内部读写(§2.4) | `job` |
| 外部用户 | — | — | **不支持**(下述理由) | — |

**外部用户的结论:期一至期四不支持作为主体。** 理由(均为主程序现行契约):

1. 外部用户只能从小程序或手机网页登录(主程序契约§3.8);用户端菜单接口 `GET /app-menu` 没有「允许外部用户」修饰(主程序契约§3.7.4 路由总表 `Authenticated` 组),「外部应用」入口对外部用户不存在。
2. 智能体对话的前提是「不是外部用户」(主程序契约§10.4.1),不会出现代表外部用户的工具调用。
3. 外部用户的数据范围模型是 `related`(与本人档案关联,主程序契约§3.6.2),数据基座的行过滤没有等价写法,硬接会成为越权面。

落地:组织快照不含外部用户;统一登录或代表用户令牌解析出的用户不在成员快照里 → 401 `unauthorized`(与「用户不存在」同一回应);授权的主体不能是预置角色 `external`(保存时 422 `grant_invalid`,问题码 `external_subject`)。外部用户另绑的业务角色上的授权对他无效,因为他根本无法通过认证。将来若要给经销商、会员看数据,走「数据服务接口 + 应用」或另立方案,不在本文范围。02 §7 已同口径(外部用户暂不作为主体);《03》§2.2 规则 3 规定代表用户令牌只签给 `kind = 'member'` 的启用成员,从源头上不会出现外部用户的代表令牌。

### 2.3 主体上下文 `Principal`

每个请求在入口解析出一份主体上下文,网关与判定只读它:

| 字段 | 类型 | 说明 |
|---|---|---|
| `tenant_id` | uuid | 等同主程序租户编号(02 §12) |
| `kind` | `member` / `app` / `system` | — |
| `user_id` | uuid 或空 | 成员与智能体代表用户时有值 |
| `account_role` | `owner` / `admin` / `member` | 取自快照;`owner` 走 §10.1 第 9 条的隐含全部 |
| `department_id` | uuid 或空 | 没有部门为空 |
| `department_tree` | uuid[] | 本部门及全部下级,快照里现算;没有部门为空数组 |
| `roles` | text[] | 全部绑定的角色 key,含预置 `owner`/`admin`/`member` |
| `attrs` | map<key, 值数组> | 用户属性现值(§8) |
| `channel` | 见 §1 | — |
| `authz_version`、`policy_version` | int | 本次判定用的两个版本号,写进访问审计 |
| `agent` | 对象或空 | 智能体渠道:`turn_id` 取代表令牌声明 `trn`、`tool` 取声明 `tcl`(《03》§2.2,以令牌为准);`agent_key`、`agent_version`、`entry_channel`、`trial` 取 `tools/call` 的 `_meta` 键 `zens/agent_key`、`zens/agent_version`、`zens/channel`、`zens/trial`(《03》§9.3.5)。`_meta` 只用于审计与展示,**不作权限依据**(《03》§13.1:扩展不得信任请求体里的身份字段) |
| `app_id` | uuid 或空 | 应用主体 |
| `on_behalf_token` | 只在内存 | 代表用户的主程序短期令牌(统一登录 300 秒、工具调用 120 秒,《03》§2.2);只用于认人,不落库、不进日志 |
| `request_id` | uuid | 入口生成(不采信请求头里的同名值,与主程序契约§1.7.9 一致) |

### 2.4 系统任务与建模的权限口径

df-worker 的同步、建模、质量检查、本体镜像、保留清理以 `system` 主体运行,直接读写物理表,不经行列规则。为防止「借流水线提权」,施加以下约束:

| # | 规则 | 违反时 |
|---|---|---|
| 1 | 系统主体只在流水线内部读写,不向任何人返回结果行;任何「给人看」的输出(质量检查的样例行、模型预览、同步预览)一律以**查看人**身份重新过网关取数 | — |
| 2 | 保存或发布 SQL 模型时,作者必须对模型引用的每个数据集持 `query`、且合并后**不限行**,对引用到的每一列合并规则为「可见」;否则拒绝保存;每次运行前按负责人当下的授权重判,失去授权则该次运行失败(《08》§7.3 第 5 条、§7.6)。理由:模型以系统身份全量执行,作者若能写模型就能把自己看不到的数据物化到自己能看的数据集 | 403 `model_source_forbidden`(《08》同码) |
| 3 | 模型产出列的敏感级默认取其列级血缘上游列敏感级的最高者(`public` < `internal` < `masked` < `secret`);业务类型同样沿血缘带过来;作者可调高,调低走 §11 第 9 条 | — |
| 4 | 模型产出的数据集默认没有任何授权(所有者与管理员的通配授权除外,§3.2) | — |
| 5 | 用户写的模型 SQL 与查询 SQL 过同一套语法白名单与名称解析(§17、§18);写入外壳(`CREATE TABLE AS`、`INSERT`)由流水线生成,不接受用户写 | 400 同网关错误码 |

## 3. 功能点

### 3.1 目录

数据基座自己的功能点,命名 `df.<域>.<动作>`(02 §12),授给**主程序角色**。功能点只管「能不能用某个功能」,数据本身仍逐资源按授权判定。

| key | 名称 | 覆盖 | 期 |
|---|---|---|---|
| `df.catalog.view` | 数据目录 | 进入目录与搜索;每个数据集是否出现仍按 `discover` | 一 |
| `df.sql.use` | SQL 控制台 | 在控制台写 SQL;数据仍按 `query` | 一 |
| `df.source.manage` | 数据源管理 | 新建、编辑、删除数据源;凭证;连通测试;元数据发现 | 一 |
| `df.dataset.manage` | 数据集管理 | 登记数据集、改列元数据(业务类型、敏感级、说明、脱敏函数)、管理空间 | 一 |
| `df.action.manage` | 动作管理 | 定义、预演、停用动作 | 一 |
| `df.master_sync.manage` | 主数据同步 | 主数据同步(数据集 → 主程序对象类型)映射的增删改、启停与手动运行(《06》§8);来源数据集的授权另按《06》§8.1 判 | 一 |
| `df.policy.manage` | 授权与用户属性 | 授权增删改、功能点授予、用户属性定义与取值 | 一 |
| `df.audit.view` | 审计与体检 | 访问审计、操作审计、权限体检(§13) | 一 |
| `df.settings.manage` | 数据基座设置 | 租户级限额、模型配置、留存期 | 一 |
| `df.pipeline.manage` | 同步与建模 | 同步、模型、调度、数据质量 | 二 |
| `df.metric.manage` | 指标与语义 | 语义模型、指标 | 三 |
| `df.dashboard.create` | 新建面板 | 新建面板;编辑他人面板仍要该面板的 `manage` | 三 |
| `df.metric.certify` | 认证指标 | 把指标标为「已认证」(《09》),撤销认证 | 三 |
| `df.ask.use` | 智能问数 | 在数据基座页面使用智能问数 | 三 |
| `df.ask.curate` | 核验已验证问答 | 审核、核验、停用智能问数的已验证问答(《10》) | 三 |
| `df.api.manage` | 数据服务接口 | 发布接口、管理应用与凭证 | 三 |

- 目录是代码里的唯一常量表,顺序即页面展示顺序;`GET /api/v1/permission-catalog` 原样返回(路径以《12》为准)。
- 默认授予按 §3.2:所有者隐含全部,预置角色 `admin` 开通时写入全部功能点(含 `df.master_sync.manage`),`member` 只有 `df.catalog.view`。
- 功能点授予存为「角色 key → 功能点集合」,一个角色一行;授予变化同事务写操作审计并使 `policy_version` 加一。

### 3.2 初始引导

| 主程序账号身份 | 数据基座功能点 | 数据访问 |
|---|---|---|
| `owner` 所有者 | 隐含全部,不写授予行,不可收回 | 隐含对全部资源全部动作、不限行、列默认「可见」(仍受 §9.4 智能体封顶) |
| `admin` 管理员 | 租户开通时给预置角色 `admin` 写入全部功能点(可改) | 开通时写一条种子授权:主体 `role:admin`,资源 `all`,动作 `discover query export manage`,不限行,`column_default = visible`(可改、可删) |
| `member` 成员 | 开通时给预置角色 `member` 写入 `df.catalog.view`(可改) | 无;按需授权 |

即「主程序租户的所有者与管理员默认是数据基座管理员」。种子授权与种子功能点由 `system` 写入,写操作审计,`created_by` 为空。

### 3.3 判定位置

功能点在接口入口判(路由登记,参照主程序契约§3.7.3 的写法:每条 `/api/v1` 路由必须登记规格,零值注册即报错),缺失返回 403 `permission_denied`,`details.missing = "feature:<key>"`。网关只认 `sql` 渠道要 `df.sql.use`;其余渠道的取数不要功能点(数据权限由授权决定)。

**兼任规则**:`df.metric.certify`、`df.ask.curate` 在本租户**没有授给任何角色**时,持 `df.metric.manage` 的人视同持有(含按 §11 第 7 条授出);一旦有任一角色被授予,兼任即失效,只认显式持有。所有者照常隐含全部。理由:小客户常常是同一个人既维护指标又认证口径,先默认兼任,分工明确后再拆开。判定:`has(f) or (f in {certify, curate} and not tenant_granted(f) and has("df.metric.manage"))`,`tenant_granted` 随策略快照缓存(§12)。

## 4. 资源与动作

### 4.1 资源层级

| 资源 | 标识 | 层级关系 | 说明 |
|---|---|---|---|
| 全部 `all` | — | 顶层通配 | 覆盖租户内全部数据集(含以后新建) |
| 空间 `space` | 空间 key | 数据集的容器 | 每个数据源一个空间(源键),湖仓按层 `raw`/`dwd`/`dws`/`ads`,本体镜像 `zens`(02 §12);空间授权覆盖其中全部数据集(含以后新建) |
| 数据源 `source` | 数据源 id | 与同名空间一一对应,但权限独立 | 只管「连接」这件事:看到它、改配置与凭证 |
| 数据集 `dataset` | 数据集 id(或逻辑名 `<空间>.<名>`) | 属于一个空间 | 取数的基本单位;分类 `federated`/`lake`/`api` |
| 列 `column` | 数据集内列 id | 数据集的子资源 | **不单独授权**,经数据集授权里的列规则控制(§9) |
| 指标 `metric` | 指标 key | 引用一个或多个数据集 | 见 §4.3 |
| 面板 `dashboard` | 面板 id | 卡片引用指标或数据集 | 见 §4.3 |
| 数据服务接口 `data_api` | 接口 id | 固定 SQL 或指标 | 见 §4.3 |
| 动作 `action` | 动作 id | 对某个数据源的写回 | 见 §4.3 |

### 4.2 动作含义与包含关系

| 动作 | 含义 | 隐含 |
|---|---|---|
| `discover` 看目录 | 在目录、搜索、智能体说明书里看到资源存在及其元数据(名称、说明、可见与脱敏列的列名、类型、业务类型) | — |
| `query` 查询 | 取数:SQL、语义查询、面板渲染、智能体读数、数据服务接口执行 | `discover` |
| `export` 导出 | 以「导出」用途取数并下载文件(行数上限更高,§24) | `query`、`discover` |
| `write` 写 | 数据集:向湖表写入(上传替换或追加、手工修正,期二;由 `df-worker` 执行,`df-server` 不写湖仓,02 §3.1);动作:发起与执行写回 | `discover` |
| `manage` 管理 | 改资源定义与元数据、删除;**不含**取数 | `discover` |

- 保存时自动补齐隐含动作,存储与返回按 `discover query export write manage` 顺序(与主程序「各动作隐含 view」的做法一致,主程序契约§3.6.1)。
- `manage` 不隐含 `query`。理由:常见分工是「IT 管连接与元数据、业务看数据」,把两者绑死会迫使管理连接的人看全部数据。需要两者兼有就同时授。

### 4.3 各资源适用的动作

| 资源 | discover | query | export | write | manage | 备注 |
|---|---|---|---|---|---|---|
| `all` / `space` | ✓ | ✓ | ✓ | ✓(仅湖表) | ✓ | 通配授权不得带行过滤与显式列规则(§5.4 `not_generic`) |
| `source` | ✓ | — | — | — | ✓ | 看到它的存在;改配置与凭证 |
| `dataset` | ✓ | ✓ | ✓ | ✓(仅 `lake`;`federated`/`api` 不适用) | ✓ | 行过滤与列规则只挂在这里 |
| `metric` | ✓ | ✓ | — | — | ✓ | `query` = 可在查询、面板、智能体里用这个指标;底层数据仍按查看人对底层数据集的决策计算 |
| `dashboard` | ✓ | ✓ | ✓ | — | ✓ | `query` = 打开查看;每张卡片的数据按查看人自己的权限算,算不出的卡片显示「无权限」 |
| `data_api` | ✓ | ✓ | — | — | ✓ | `query` 授给应用 = 可调用;授给成员 = 可在页面试调。执行时应用还需对底层数据集持 `query`(§2.2 应用行) |
| `action` | ✓ | — | — | ✓ | ✓ | `write` = 可发起(生成预览)与执行;执行时按确认人当下权限重判(02 §7 第 6 条) |

不适用的组合保存时报 422 `grant_invalid`,问题码 `action_not_applicable`。

**不做「指标直通」**:不提供「持有指标的 query 就能绕过底层数据集授权取聚合值」的口径。理由:直通需要第二种执行身份,是额外的提权面;「只给看汇总不给看明细」用汇总层(`dws`/`ads`)数据集加授权即可满足。

## 5. 授权 grant

### 5.1 字段

| 字段 | 类型 | 必填 | 约束 | 说明 |
|---|---|---|---|---|
| `id` | uuid | 服务端生成 | — | — |
| `tenant_id` | uuid | 服务端 | — | 行级安全隔离 |
| `subject_type` | `role` / `department` / `department_tree` / `member` / `everyone` / `app` | 是 | — | 主体类型 |
| `subject_ref` | text | `everyone` 以外必填 | `role`:快照里的角色 key,不得为 `external`;`department`/`department_tree`:部门 id;`member`:成员 id;`app`:应用 id | 主体值 |
| `resource_type` | `all` / `space` / `source` / `dataset` / `metric` / `dashboard` / `data_api` / `action` | 是 | — | — |
| `resource_ref` | text | `all` 以外必填 | 空间与指标为 key(指标一律按 key 引用,05 §15 C15),其余为 id;接口层也接受数据集逻辑名并换成 id | — |
| `actions` | text[] | 是 | 1–5 项,§4.3 适用;保存时补隐含动作 | — |
| `row_filter` | jsonb 或 null | 否 | 只用于 `dataset` 资源且动作含 `query` 或 `export`;语法 §6 | null = 不限行 |
| `column_default` | `by_sensitivity` / `visible` | 否,缺省 `by_sensitivity` | 只用于 `dataset`/`space`/`all` | 未在 `column_rules` 里写的列按此取规则(§9.2) |
| `column_rules` | jsonb `{"<列名>": "visible"\|"mask"\|"hidden"}` | 否 | 只用于 `dataset`;接口层用列名,存储按列 id(列改名不丢规则) | — |
| `channels` | text[] 或 null | 否 | ⊆ `web sql agent dashboard open_api`;`app` 主体只能是 null 或 `["open_api"]`;成员类主体不得含 `open_api` | null = 全部适用渠道 |
| `valid_from` / `valid_until` | timestamptz 或 null | 否 | 两者都有时 `valid_from < valid_until` | 生效期:含起点、不含终点 |
| `note` | text | 否 | ≤ 500 字 | 备注,如审批单号 |
| `created_by` / `created_at` / `updated_by` / `updated_at` | — | 服务端 | — | 系统写入时 `created_by` 为空 |
| `version` | int | 服务端 | 乐观锁,修改必须带读到的值 | 不一致 409 `version_conflict` |

上限【假设】:每租户 ≤ 5000 条授权,每数据集 ≤ 200 条(超过说明该用角色归并),超出 422 `grant_invalid`,问题码 `too_many_grants`。

### 5.2 主体匹配

| `subject_type` | 匹配条件(对成员主体) |
|---|---|
| `role` | `subject_ref ∈ principal.roles` |
| `department` | `principal.department_id = subject_ref` |
| `department_tree` | `principal.department_id ∈ subtree(subject_ref)`(以当前快照的部门树现算) |
| `member` | `principal.user_id = subject_ref` |
| `everyone` | 任意启用中的成员 |
| `app` | 只匹配 `principal.app_id = subject_ref` 的应用主体;成员主体永不匹配 |

主程序里删掉的角色、部门、成员使授权「悬空」:不匹配任何人,页面标「失效」,不自动删除(留痕)。行过滤字面量里写死的部门 id 不追踪,与主程序契约§3.3.1 同口径。

### 5.3 资源匹配

数据集 D(空间 S)被以下授权覆盖:`resource_type = dataset` 且指向 D;`resource_type = space` 且为 S;`resource_type = all`。数据集删除时其专属授权级联删除(写操作审计);空间与 `all` 授权不受影响。

### 5.4 保存校验

全部问题一次返回:422 `grant_invalid`,`details.problems = [{"path","code","message"}]`(写法同主程序契约§3.5.6 的 `scope_invalid`)。

| `code` | 何时 |
|---|---|
| `unknown_subject` | 角色、部门、成员、应用不存在 |
| `external_subject` | 主体是预置角色 `external` |
| `unknown_resource` | 资源不存在 |
| `unknown_action` / `action_not_applicable` | 动作不认识 / 不适用于该资源(§4.3) |
| `row_filter_not_applicable` | 非 `dataset` 资源带行过滤;或动作不含 `query`/`export` 却带行过滤 |
| `not_generic` | `space`/`all` 授权带了行过滤或 `column_rules` |
| `bad_filter` | 行过滤不合 §6.1 语法 |
| `unknown_column` | 行过滤或列规则引用的列不存在 |
| `bad_operator` / `type_mismatch` | 运算符不适用于列类型 / 值或变量类型不相容(§6.4) |
| `unknown_var` / `list_var_requires_in` / `var_not_applicable` | 变量不认识 / 列表变量配了非 `in`/`not_in` / 应用主体用了 `$user.*` |
| `inherit_invalid` | `inherit_object` 的对象、列、匹配方式不成立(§7.1) |
| `too_complex` | 超过 §6.7 上限 |
| `bad_column_rule` | 列规则取值不是 `visible`/`mask`/`hidden`(列名不存在报 `unknown_column`) |
| `bad_channel` / `bad_validity` | 渠道不合规 / 生效期倒置 |
| `too_many_grants` | 超过 §5.1 上限 |

元权限(§11)在校验之后判:403 `self_grant_forbidden` / `grant_exceeds_own`。保存成功同事务写操作审计(`before`/`after` 为整条授权)并使 `policy_version` 加一。

### 5.5 示例

```json
{"subject_type": "role", "subject_ref": "sales",
 "resource_type": "dataset", "resource_ref": "crm.customers",
 "actions": ["discover", "query"],
 "row_filter": {"col": "region", "op": "in", "value": {"var": "$user.attr.region"}},
 "column_default": "by_sensitivity",
 "column_rules": {"credit_limit": "hidden"},
 "channels": null, "valid_from": null, "valid_until": "2027-06-30T16:00:00Z",
 "note": "销售看本人负责地区的客户;授信额度不可见"}
```

## 6. 行过滤表达式

### 6.1 语法(JSON 条件树)

```text
Node    := All | Any | Not | Leaf | Inherit          每个节点对象只能有一种形态的键,多余键报 bad_filter
All     := {"all": [Node, …]}                         1–20 个子节点,取「且」
Any     := {"any": [Node, …]}                         1–20 个子节点,取「或」
Not     := {"not": Node}
Leaf    := {"col": "<列名>", "op": "<运算符>", "value": Value}      is_null / not_null 不写 value
Inherit := {"inherit_object": {"object": "<主程序对象 key>", "match": "record_id" | "identity", "columns": ["<列名>", …]}}
Value   := 字面量 | [字面量, …] | {"var": "<变量>"} | {"rel": "<相对时间词>"} | {"from": "<YYYY-MM-DD>", "to": "<YYYY-MM-DD>"}
字面量  := JSON 字符串 | 数字 | true | false            不接受 null(判空用 is_null)
```

- 变量写成对象 `{"var": "$user.id"}`,字符串 `"$user.id"` 只是普通字面量。理由:与主程序 `{"var":"me"}` 的写法同构,避免把真实数据 `$` 开头的字符串误当变量。

### 6.2 运算符

列类型族按数据集登记的引擎类型归类:**文本**(`VARCHAR`、`UUID`)、**整数**(`TINYINT`…`HUGEINT` 及无符号)、**小数**(`DECIMAL`、`FLOAT`、`DOUBLE`)、**布尔**、**日期**(`DATE`)、**时间戳**(`TIMESTAMP` 各精度、`TIMESTAMPTZ`)。其余类型(`TIME`、`INTERVAL`、`BLOB`、`LIST`、`STRUCT`、`MAP`、`JSON` 等)不能用于行过滤(`type_mismatch`)。

| `op` | `value` | 适用类型族 | 译为(`c` 为物理列,`p` 为字面量) |
|---|---|---|---|
| `eq` / `ne` | 标量或标量变量 | 文本、整数、小数、布尔、日期、时间戳 | `c = p` / `c <> p` |
| `gt` / `gte` / `lt` / `lte` | 标量或标量变量 | 文本、整数、小数、日期、时间戳 | `c > p` 等 |
| `in` / `not_in` | 数组 1–1000 项;或任意变量 | 文本、整数、小数、日期 | `c IN (p1, …)` / `c NOT IN (p1, …)` |
| `between` | 两项数组 `[低, 高]`,含两端 | 整数、小数、日期、时间戳 | `c BETWEEN p1 AND p2` |
| `in_range` | `{"rel"}` 或 `{"from","to"}` | 日期、时间戳 | 日期:`c BETWEEN 起 AND 止`;时间戳:`c >= 起日 00:00 AND c < 止日次日 00:00`(业务时区,02 §12) |
| `starts_with` / `contains` | 文本标量 | 文本 | `starts_with(c, p)` / `contains(c, p)`,区分大小写 |
| `is_null` / `not_null` | 不写 | 上述全部 | `c IS NULL` / `c IS NOT NULL` |

相对时间词取值与换算同主程序契约§6.7.2 的规范写法(`today`、`last_month`、`last_n_days:N`、`last_n_months:N` 等),在**判定时**按业务时区换算成含两端的日期区间,所以「近 12 个月」每天自动滚动。

### 6.3 变量

| 变量 | 类型 | 取值 | 取不到值 |
|---|---|---|---|
| `$user.id` | 文本标量 | 用户 id | 应用、系统主体 |
| `$user.department` | 文本标量 | 部门 id | 没有部门 |
| `$user.department_tree` | 文本列表 | 本部门及全部下级的 id | 没有部门 |
| `$user.roles` | 文本列表 | 全部角色 key,含预置 `owner`/`admin`/`member` | 应用、系统主体 |
| `$user.attr.<key>` | 按属性定义:单值为标量,多值为列表 | §8 | 没设置、推导不出、多值为空数组 |

- 列表变量只能配 `in` / `not_in`(否则 `list_var_requires_in`);标量变量配 `in` / `not_in` 视为一项的列表。
- 授给应用的授权不得出现 `$user.*` 与 `inherit_object`(`var_not_applicable`)。

### 6.4 类型检查(保存时)

| 列类型族 | 可接受的字面量 | 可接受的变量 |
|---|---|---|
| 文本 | JSON 字符串 | `$user.id`、`$user.department`、`$user.department_tree`、`$user.roles`、文本型属性 |
| 整数 | 无小数部分的 JSON 数字 | 数值型属性 |
| 小数 | JSON 数字,或十进制数字字符串(如 `"123.45"`,避免浮点误差) | 数值型属性 |
| 布尔 | `true` / `false` | 布尔型属性 |
| 日期 | `"YYYY-MM-DD"` | 日期型属性 |
| 时间戳 | 带偏移的 RFC 3339;`in_range` 也接受 `"YYYY-MM-DD"` | 日期型属性(按当天起止) |

不合 → 422 `grant_invalid`,问题码 `type_mismatch`,`path` 指到节点(如 `row_filter.all[1].value`)。不带时区的 `TIMESTAMP` 列按业务时区的本地时间解释【假设:客户库里不带时区的时间普遍是本地时间】。

### 6.5 空值与取不到值

1. **三值逻辑**:列为 NULL 时,除 `is_null` 外的运算都得「未知」,该行不命中;`not` 作用在「未知」上仍是「未知」,同样不命中。与主程序「空值只满足 empty」一致(主程序契约§5.3.2 规则 1)。要连空值一起放进来,显式写 `{"any": [<条件>, {"col": "x", "op": "is_null"}]}`。
2. **变量取不到值 → 整条授权的行条件为 FALSE**(该授权不贡献任何行),而不是只把那个叶子置假。理由:叶子置假在 `not` 下会翻成真而放宽,例如 `{"not": {"col": "region", "op": "eq", "value": {"var": "$user.attr.region"}}}` 在属性缺失时会变成「除空值外全部可见」。与主程序「变量取不到值时这条范围命中空集」同口径(主程序契约§3.6.2;ZenS 仓库 `backend/internal/authz/scope.go:280`)。
3. 多值属性设成空数组按「取不到值」处理。
4. **与 V1 实测网关的有意差异**:V1 `gateway.py` 对「变量缺失」报 `policy_error` 拒绝整条查询,因为它的策略输入是已合并好的单份策略。正式实现有多条授权取「或」,整条拒绝会让一条授权的缺值连累另一条本应生效的授权(例:A 授权引用了没设置的属性,B 授权不限行),所以按本条「该授权为 FALSE」执行;`policy_error` 只用于策略本身损坏(行过滤引用的列 id 已不在登记里却未标失效、未知运算符、未知脱敏函数),见 §28。两种处理都是「失败时少给」。

### 6.6 翻译为 SQL

1. 产物是 sqlglot 语法树片段,**从不拼接字符串**。
2. 列引用 = `exp.column(<物理列名>, table="__src")`,物理列名只取自数据集登记,不来自请求;生成时标识符全部加引号。
3. 每个值(字面量与变量取值)都构造成 sqlglot 字面量节点(`exp.Literal.string`、`exp.Literal.number`、`exp.Boolean`),由生成器负责转义;列表展开成多个字面量。V1 实测:注入串(`east' OR '1'='1`、反斜杠、`'; DROP TABLE`)始终只是一个字面量,查出 0 行,物理表完好(附录 A E-81)。日期时间值写成 `CAST('<值>' AS <列的引擎类型>)`。
4. `all` / `any` / `not` 译为带括号的 `AND` / `OR` / `NOT`;常量折叠:`any` 里有 TRUE 则 TRUE,`all` 里有 FALSE 则 FALSE。
5. 一个数据集的多条授权取「或」:`(条件1) OR (条件2)`;任一条授权不带行过滤 → 整体 TRUE(不加 `WHERE`)。全部为 FALSE → `WHERE FALSE`(已探针:DuckDB 正常返回 0 行)。
6. `inherit_object` 叶子的译法见 §7.2。

示例:授权行过滤

```json
{"all": [{"col": "region", "op": "in", "value": {"var": "$user.attr.region"}},
         {"not": {"col": "status", "op": "eq", "value": "closed"}},
         {"col": "created_at", "op": "in_range", "value": {"rel": "last_n_months:12"}}]}
```

主体属性 `region = ["华东","华南"]`,判定日 2026-12-16(业务时区 Asia/Shanghai),`created_at` 为 `TIMESTAMPTZ`,译为:

```sql
WHERE ("__src"."region" IN ('华东', '华南')
   AND NOT ("__src"."status" = 'closed')
   AND "__src"."created_at" >= CAST('2025-12-17T00:00:00+08:00' AS TIMESTAMPTZ)
   AND "__src"."created_at" <  CAST('2026-12-17T00:00:00+08:00' AS TIMESTAMPTZ))
```

(`last_n_months:12` = 「12 个月前的同一天的次日到今天」,同主程序契约§6.7.2。)

### 6.7 上限

一条行过滤:节点 ≤ 50、嵌套深度 ≤ 6、`in` 字面量数组 ≤ 1000 项、单个字符串 ≤ 1000 字、`inherit_object` ≤ 2 个。超出 `too_complex`。【假设】理由:管理员手写的规则在这个量级内;更大的名单应建成数据集或用户属性。

## 7. 随本体可见 `inherit_object`

用途:数据集的某列是主程序某对象类型的记录编号或识别键,要求「用户在主程序里能看到哪些记录,在这里就只看到对应的行」。02 §6 规定本体镜像数据集(空间 `zens`)默认如此。

### 7.1 写法与校验

```json
{"inherit_object": {"object": "work_order", "match": "record_id", "columns": ["record_id"]}}
{"inherit_object": {"object": "customer", "match": "identity", "columns": ["customer_code"]}}
```

| 键 | 规则 | 不合时(`inherit_invalid`) |
|---|---|---|
| `object` | 主程序已发布本体里的对象类型 key(经 `open-read` 读到的本体快照) | 对象不存在 |
| `match` | `record_id`:列里存主程序记录编号;`identity`:列里存该对象「识别方式」的属性值(主程序契约§4.5.3,1–3 个属性) | 取值不认识;`identity` 时对象没设识别方式 |
| `columns` | `record_id` 时恰好 1 列;`identity` 时列数 = 识别方式属性数,顺序一致;列须为文本族 | 列数不符、列不存在、类型不符 |

- 本体镜像数据集开通时,系统写一条种子授权:主体 `everyone`,资源该镜像数据集,动作 `query`,行过滤 `inherit_object(<对象>, record_id, [record_id])`,`column_default = by_sensitivity`。镜像列的业务类型与敏感级照抄主程序属性(主程序契约§6.2、§6.3)。
- **字段继承**:当授权的数据集是对象 X 的镜像、且行过滤含 X 的 `inherit_object` 时,该授权内凡是映射到「该用户在主程序里不可见的属性」的列一律按「隐藏」(主程序契约§3.6.6 合并后的 `hidden`)。理由:只继承行不继承列,会把主程序对他隐藏的字段经镜像漏出来。其它授权仍按 §10 取最宽合并。

### 7.2 取可见集合的算法

<!-- name: 07-随本体可见取数 -->
```mermaid
---
config:
  theme: base
  look: classic
  layout: dagre
  themeVariables:
    signalColor: '#6B7280'
    signalTextColor: '#1F2937'
    actorBkg: '#FFFFFF'
    actorBorder: '#6B7280'
    actorTextColor: '#1F2937'
    actorLineColor: '#D1D5DB'
    noteBkgColor: '#FFF4D6'
    noteBorderColor: '#B8791A'
---
sequenceDiagram
  participant GW as 网关
  participant C as 可见集合缓存
  participant ZS as 主程序开放读取
  participant EN as 引擎实例
  GW->>C: 查(租户, 用户, 对象, 匹配方式, authz_version)
  alt 命中且未过期
    C-->>GW: 不受限 / 编号集合 / 不可见属性
  else 未命中
    GW->>ZS: list 模式:服务账号令牌 + user_id + 对象(分页)
    ZS-->>GW: 不受限标志或一页编号、不可见属性、authz_version
    Note over GW,ZS: 累计超过上限即中止,报 inherit_set_too_large
    GW->>C: 写入(存活 60 秒)
  end
  GW->>EN: 注册本次查询专用临时关系 __vis_n
  GW->>EN: 执行改写后的 SQL(半连接可见集合)
  GW->>EN: 查询结束删除临时关系
```

逐步规则:

| 步 | 动作 | 失败 |
|---|---|---|
| 1 | 主体必须是成员(含智能体代表用户) | 应用、系统主体不会走到这里(保存时已拒) |
| 2 | 查缓存,键 `(tenant_id, user_id, object, match, authz_version)` | — |
| 3 | 以**服务账号**调《03》§7.3 `POST /open/authz/visible` 的列举模式(`mode = list`,服务账号须有 `authz.check` 范围),带 `user_id`、`object`、`match`(照抄授权里的写法)、`limit = 5000`,按 `next_cursor` 翻页;前后两页 `authz_version` 不同 → 丢弃已取的页、从首页重取(《03》§7.3 要求),最多重取 2 次【假设】;单次 3 秒超时,总预算 `min(5 秒, 渠道超时 ÷ 2)`。不需要该用户在线的令牌,所以面板订阅、定时导出等离线任务同样可用 | 主程序回 404 `not_found`(已不是启用中的成员):401 `unauthorized`(并结束其会话);404 `object_type_not_found`,或 422(识别方式未设或被暂停):422 `policy_error`;超时、连接失败、429、5xx、重取后版本仍在变:503 `zens_unavailable` |
| 4 | 主程序回「不受限」→ 集合 = 全部,不再分页;否则累计编号,超过 `DF_INHERIT_MAX_KEYS`(默认 20000)立即中止 | 422 `inherit_set_too_large` |
| 5 | `identity` 匹配:列举模式直接回识别方式各属性按主程序契约§4.5.1 归一化后的字符串数组(字符串去首尾空白、数字按数值取文本);网关对本方的列做同口径处理后比较(文本列 `trim(CAST(… AS VARCHAR))`)。归一化不一致只会少匹配、不会多匹配【待实测:数字、日期类识别属性两侧的文本形式逐值一致】。识别值只进临时关系,不进返回、错误与审计(《03》§7.3、§13.9) | — |
| 6 | 写缓存;把集合注册成本次查询专用的临时关系 `__vis_<n>`(列 `k1`…`k3`,`VARCHAR`),查询结束即删 | 引擎注册失败:503 `engine_unavailable` |

译为 SQL(在安全派生表内部):

| 集合 | 译为 |
|---|---|
| 不受限 | TRUE |
| 空 | FALSE |
| 单列 | `CAST("__src"."c1" AS VARCHAR) IN (SELECT "k1" FROM "__vis_n")`(`identity` 时列引用外再套 `trim(…)`,下行同) |
| 多列(识别方式 2–3 个属性) | `EXISTS (SELECT 1 FROM "__vis_n" AS "__v" WHERE "__v"."k1" = CAST("__src"."c1" AS VARCHAR) AND "__v"."k2" = CAST("__src"."c2" AS VARCHAR))` |

主程序不可用时**显式失败**(503),不当成空集合(会让用户误以为「没有数据」),也不当成不受限。

### 7.3 上限与超限

- 上限 20000【待实测:两万个编号经主程序分页拉取的耗时、引擎半连接开销;以《21》回填后可调,范围 1000–200000】。
- 超限时报 422 `inherit_set_too_large`,`message`:「你在主程序中可见的「<对象名>」记录超过 20000 条,无法按「随本体可见」过滤,请联系管理员改用显式行过滤」;`details = {"object","limit"}`。
- 不截断(截断后的结果看起来完整、实则缺数),不退化为不限(越权)。
- 不在数据基座里复刻主程序的范围算法:违反分离铁律 1(不复制主程序内部代码),且两边口径会漂移。管理员可为大范围用户另写显式行过滤(镜像数据集里有部门、负责人等列)。

### 7.4 缓存与失效

| 项 | 值 |
|---|---|
| 键 | `(tenant_id, user_id, object, match, authz_version, record_epoch)`;`record_epoch` 是该对象的对象纪元(期四起,《22》§2.5;没有行按 0) |
| 存活 | `DF_INHERIT_TTL_SECONDS`,默认 60(范围 10–600) |
| 容量 | 每进程 ≤ 2000 条、编号总数 ≤ 500 万,按最近最少使用淘汰【假设】 |
| 作废 | 主程序权限版本变化(键自然变);期四起收到该对象的记录变更事件时对象纪元加一(键自然变,该租户该对象的全部条目随之作废,多进程无需互相通知);权限体检里的「刷新」按钮 |

记录内容变化(例如工单改了所属部门)不改主程序权限版本,只能靠存活期或期四事件:可见集合最长滞后 60 秒(期四事件为秒级,《22》§2.5),两个方向都可能(已知局限 L4)。

### 7.5 依赖的主程序接口

《03》§7.3 的 `POST /open/authz/visible` 有判定、列举两种模式(决策见《19》ADR-26),本文依赖下表字段(以《03》正文为准)。

| 项 | 规定 |
|---|---|
| 认证 | 服务账号令牌,范围 `authz.check`(《03》§2.5) |
| 列举模式(行过滤用) | 入参 `mode = list`、`user_id`、`object`、`match`(`record_id` / `identity`)、`cursor`、`limit`(1–5000);出参 `unrestricted`(为真时不分页)、`items`(记录编号,或识别值字符串数组)、`next_cursor`、`hidden_properties`(该用户在该对象上合并后为 `hidden` 的属性 key,用于 §7.1 字段继承,主程序契约§3.6.6)、`authz_version`(每页都回);限流每安装每分钟 300 次 |
| 判定模式(体检用) | `mode = check`、`ids`(1–1000 个)、`action`;返回 `visible`(`ids` 的可见子集);本文只在权限体检(§13)里抽查,不用于行过滤 |
| 口径 | 记录列表的读范围,不含「待办附带可见」(主程序契约§3.6.5 只对详情放开) |

## 8. 用户属性(ABAC)

### 8.1 定义

| 字段 | 约束 | 说明 |
|---|---|---|
| `key` | `^[a-z][a-z0-9_]{0,62}$`,租户内唯一 | 行过滤里写 `$user.attr.<key>` |
| `label` | 1–50 字 | — |
| `value_type` | `string` / `number` / `date` / `boolean` | 决定能配哪些列(§6.4) |
| `multi` | 布尔 | 多值时变量是列表 |
| `source` | `manual` / `import` / `dept_code` / `dept_map` | 取值来源 |
| `dept_map` | `{"<部门 id>": [值, …]}` | 仅 `dept_map` |
| `inherit_down` | 布尔,缺省 true | 仅 `dept_map`:用户部门没配映射时,沿上级找最近一个有映射的部门 |
| `description` | ≤ 200 字 | — |

上限【假设】:每租户 ≤ 50 个属性;每人每属性 ≤ 100 个值;字符串值 ≤ 200 字。

### 8.2 取值来源

| `source` | 怎么得到值 | 取不到值的情形 |
|---|---|---|
| `manual` | 管理员逐人填写 | 没填 |
| `import` | 导入 CSV:两列 `email,value`,多值用英文分号分隔;整批校验,逐行报错,全部通过才写入;只覆盖文件里出现的人 | 没导入 |
| `dept_code` | 用户所在部门的「编码」(主程序契约§3.3.1 规则 3) | 没部门、部门没编码 |
| `dept_map` | 按用户部门查映射,`inherit_down` 时沿上级找最近一个 | 一路都没有映射 |

- `dept_code` 与 `dept_map` 是「从主程序部门推导」,判定时从组织快照现算,部门调整随快照生效,不必重新导入。典型用法:客户库里存的是部门编码或成本中心,而不是主程序部门 id。
- 离开快照的成员,其手填与导入的值保留 30 天后清理【假设】。

### 8.3 规则

- 增删改属性定义、取值、映射:要 `df.policy.manage`;同事务写操作审计并使 `policy_version` 加一。
- 改动若使**操作者本人**的任一属性值发生变化 → 403 `self_grant_forbidden`(所有者除外)。理由:属性直接参与本人的行过滤,自改属性等于自扩数据范围(§11 第 8 条)。
- 删除被行过滤引用的属性 → 409 `attribute_in_use`,`details.grants` 列出引用它的授权 id(最多 20 个)。

## 9. 列规则与脱敏

### 9.1 三种规则

| 规则 | 含义 | 在网关里 |
|---|---|---|
| `visible` 可见 | 原值 | 安全派生表输出原列 |
| `mask` 脱敏 | 只见脱敏值 | 安全派生表输出脱敏表达式,列名不变;下游的 `WHERE`、`GROUP BY`、`ORDER BY`、`JOIN` 条件、`HAVING`、窗口、聚合**全部只能看到脱敏值**,无法拿原值做比较或推断(附录 A E-24 至 E-31) |
| `hidden` 隐藏 | 等同不存在 | 安全派生表不输出该列;目录列清单、`SELECT *` 展开、智能体说明书里都没有;引用它与引用一个不存在的列**同一回应** 400 `column_not_found` |

宽窄次序:可见 > 脱敏 > 隐藏。

### 9.2 敏感级与默认映射

列的敏感级四档与主程序一致:`public`、`internal`、`masked`、`secret`(主程序契约§6.2、§6.10);缺省按业务类型推出(主程序契约§6.3:`phone`、`email` 为 `masked`,`id_card`、`bank` 为 `secret` 且不能调低,`money`、`place` 为 `internal`,其余 `public`)。镜像列照抄主程序属性的敏感级。

`column_default = by_sensitivity` 时:

| 列敏感级 | 默认规则 |
|---|---|
| `public` | 可见 |
| `internal` | 可见 |
| `masked` | 脱敏 |
| `secret` | 隐藏 |

`column_default = visible` 时全部列默认可见(含 `secret`),只用于管理员种子授权这类场景;显式 `column_rules` 永远优先于默认。

### 9.3 脱敏函数与精确输出

记 `x = CAST(列 AS VARCHAR)`,`n = length(x)`(Unicode 码点数;已探针:`length('张三') = 2`)。所有函数:NULL → NULL,空串 → 空串;输出类型 `VARCHAR`。函数按列的业务类型选取,列元数据可用 `mask_fn` 改选表中任一函数。

| 函数 | 缺省用于业务类型 | 规则 | 示例 |
|---|---|---|---|
| `mask_phone` | `phone` | n ≥ 8:前 3 + `*`×(n−7) + 后 4;否则同 `mask_text` | `13812341234` → `138****1234`;`+8613812341234` → `+86*******1234`;`12` → `**` |
| `mask_email` | `email` | 按**最后一个** `@` 切分;用户名为空 → 原样;否则 用户名首字 + `*`×(用户名长 − 1) + `@域名`;不含 `@` → `mask_text` | `zhangsan@example.com` → `z*******@example.com`;`a@b.c` → `a@b.c`;`x@y@z.com` → `x**@z.com` |
| `mask_id` | `id_card` | n ≥ 8:前 3 + `*`×(n−7) + 后 4;否则 `mask_text` | `110101199001011234` → `110***********1234` |
| `mask_bank` | `bank` | n ≥ 8:固定 `****` + 后 4(不泄露位数);否则 `mask_text` | `6222021234567890123` → `****0123` |
| `mask_name` | `name` | n ≤ 1:`*`×n;否则 首字 + `*`×(n−1) | `张三` → `张*`;`欧阳娜娜` → `欧***`;`李` → `*` |
| `mask_address` | `place` | n < 4:`*`×n;否则 前 min(6, ⌊n/2⌋) 字 + 固定 `****` | `广东省深圳市南山区科技园1号` → `广东省深圳市****`;`上海市浦东新区` → `上海市****`;`北京` → `**` |
| `mask_money_band` | `money` | 区间文本(左闭右开):`<0`、`0–1千`、`1千–1万`、`1万–10万`、`10万–100万`、`100万–1000万`、`≥1000万` | `12345.6` → `1万–10万`;`999.99` → `0–1千`;`-5` → `<0` |
| `mask_year` | `time` | 只留年:`strftime(CAST(列 AS TIMESTAMP), '%Y')` | `1990-05-01` → `1990` |
| `mask_text` | 其余文本类与数值类(`code`、`text`、`category`、`level`、`quantity`、`percent`、`duration` 等) | n ≤ 2:`*`×n;否则 首字 + `*`×(n−2) + 尾字 | `ABC123` → `A****3`;`AB` → `**` |
| `mask_null` | `file`、布尔、`BLOB`/`LIST`/`STRUCT`/`MAP`/`JSON` 等不宜转文本的类型 | 恒为 NULL(`VARCHAR`) | — |

- `mask_phone`、`mask_email`、`mask_text` 与主程序发给智能体的脱敏值**逐字一致**(ZenS 仓库 `backend/internal/semantic/complete.go:76`),同一条数据在主程序与数据基座里给智能体的脱敏值相同。`mask_name`、`mask_address`、`mask_bank`、`mask_money_band`、`mask_year` 是数据基座补的业务类型专用规则(主程序没有对应定义):姓名保留姓氏便于称呼、银行卡固定星号数防长度泄露、金额改区间才能既可看量级又不泄露精确值。
- 脱敏后是文本:`sum`、`avg` 等数值聚合作用在脱敏列上会被引擎拒绝(400 `query_invalid`,E-30);用户写 `CAST` 想转回数值,会在执行时报转换错误(422 `query_runtime_error`,E-31)。这是预期行为。

DuckDB 表达式(网关在白名单检查**之后**内联生成,不注册成引擎函数;用到的 `repeat`、`//`、`strpos`、`reverse` 不在用户白名单里也无妨,因为白名单只检查用户写的部分与 qualify 后的树,输出自检只核对表引用,§23。已探针:下列表达式在 DuckDB 2.0.1 上输出与上表示例逐条一致;直连源整句下推时表达式在源端求值,见 §22.2 与已知局限 L13):

```sql
-- mask_text(x)
CASE WHEN x IS NULL THEN NULL
     WHEN length(x) <= 2 THEN repeat('*', length(x))
     ELSE left(x, 1) || repeat('*', length(x) - 2) || right(x, 1) END
-- mask_phone(x) 与 mask_id(x)
CASE WHEN x IS NULL THEN NULL
     WHEN length(x) >= 8 THEN left(x, 3) || repeat('*', length(x) - 7) || right(x, 4)
     ELSE mask_text(x) END
-- mask_bank(x)
CASE WHEN x IS NULL THEN NULL WHEN length(x) >= 8 THEN '****' || right(x, 4) ELSE mask_text(x) END
-- mask_email(x):u 为最后一个 @ 之前的部分,d 为从最后一个 @ 起的部分
--   u = substring(x, 1, length(x) - strpos(reverse(x), '@'))
--   d = substring(x, length(x) - strpos(reverse(x), '@') + 1)
CASE WHEN x IS NULL THEN NULL WHEN strpos(x, '@') = 0 THEN mask_text(x)
     WHEN length(u) = 0 THEN x ELSE left(u, 1) || repeat('*', length(u) - 1) || d END
-- mask_name(x)
CASE WHEN x IS NULL THEN NULL WHEN length(x) <= 1 THEN repeat('*', length(x))
     ELSE left(x, 1) || repeat('*', length(x) - 1) END
-- mask_address(x)
CASE WHEN x IS NULL THEN NULL WHEN length(x) < 4 THEN repeat('*', length(x))
     ELSE left(x, least(6, length(x) // 2)) || '****' END
-- mask_money_band(v),v 为原数值列
CASE WHEN v IS NULL THEN NULL WHEN v < 0 THEN '<0' WHEN v < 1000 THEN '0–1千'
     WHEN v < 10000 THEN '1千–1万' WHEN v < 100000 THEN '1万–10万'
     WHEN v < 1000000 THEN '10万–100万' WHEN v < 10000000 THEN '100万–1000万' ELSE '≥1000万' END
```

(上面的 `mask_text(x)`、`u`、`d` 在实现里都是就地展开的表达式子树。)

### 9.4 智能体渠道加严

渠道为 `agent` 时,每列的最终规则 = min(合并后的规则, 敏感级封顶),所有者也不例外:

| 列敏感级 | 封顶 |
|---|---|
| `public`、`internal` | 可见 |
| `masked` | 脱敏 |
| `secret` | 隐藏(永不出现,含列名、说明) |

与主程序智能体口径一致(主程序契约§6.10:`masked` 只给脱敏值,`secret` 完全不给)。给智能体的数据集说明(《11》的工具说明书)按同一结果裁剪。

### 9.5 列元数据变化

| 变化 | 规则 |
|---|---|
| 首次登记数据集 | 敏感级按业务类型推出(智能编目可建议),推不出为 `internal` |
| 已登记数据集刷新时新出现的列(源表加了列) | 敏感级置 `masked` 并标「待确认」,直到持 `df.dataset.manage` 的人确认。理由:首次登记是有人审过的动作,源端静默加列没人审,默认放成可见会漏出新敏感列 |
| 调高敏感级 | 持 `df.dataset.manage` 即可 |
| 调低敏感级 | §11 第 9 条 |
| 列删除 | 引用它的列规则失效、行过滤里引用它的授权标「失效」并按 FALSE 处理(不给行),页面提示修复 |
| 列改名 | 规则按列 id 跟随 |

以上全部同事务写操作审计并使 `policy_version` 加一。

## 10. 合并规则与决策算法

### 10.1 规则

| # | 规则 | 依据 |
|---|---|---|
| 1 | 适用授权 G = 主体匹配(§5.2)∧ 资源覆盖(§5.3)∧ 渠道在 `channels` 内(或为 null)∧ 当前时刻在生效期内 ∧ 未悬空 | — |
| 2 | 动作:G 中各授权的动作(含隐含)取并集;请求的动作不在其中 → 拒绝 | 主程序契约§3.6.3 |
| 3 | 只有**持有该动作**的授权 Q ⊆ G 参与行与列的计算 | 主程序契约§3.6.3「持有该动作的各角色」 |
| 4 | 行:Q 中任一条不带行过滤 → 不限;否则各条行条件取「或」 | 主程序契约§3.6.3 |
| 5 | 列:逐列在 Q 上取最宽(可见 > 脱敏 > 隐藏);某条授权没写该列时按其 `column_default` 与列敏感级取值 | 主程序契约§3.6.6「取最宽」 |
| 6 | 智能体渠道再按 §9.4 封顶;机密列对智能体永不出现(含所有者)——这是对第 5 条唯一的例外 | 主程序契约§6.10 |
| 7 | 没有任何授权 = 看不见,与不存在同样回应;持 `discover` 而没有 `query` 的数据集,查询时回 403 `dataset_query_forbidden`(他在目录里本来就看得到它) | 02 §7 第 3 条 |
| 8 | 合并后一列都不暴露(全部隐藏)的数据集,按「没有 query」处理 | 派生表不能没有列 |
| 9 | 所有者:隐含全部动作、不限行、全部列可见,仍受第 6 条约束 | 主程序契约§3.5.1 |

### 10.2 后果:行与列不配对

列规则在 Q 上整体取最宽,不与各自的行过滤配对。例:授权 A「行:华东;手机号可见」,授权 B「行:全部;手机号脱敏」→ 合并为「行:全部;手机号可见」。这与主程序字段权限的合并方式相同(字段规则在各角色上取最宽,与范围无关),选择一致而非更精细的「逐授权 `CASE WHEN 行条件A THEN 原值 ELSE 脱敏值`」配对,理由:①同一个人在主程序与数据基座看到的合并口径一致,便于解释;②配对表达式会让每列带上全部授权的行条件,复杂度与执行开销随授权数线性增长。缓解:授权页面检测到「同一主体可能同时命中、行过滤不同、列规则不同」的授权组合时给出提示;权限体检(§13)逐列标出取最宽的来源授权。记为已知局限 L3。

### 10.3 伪代码

```python
def decide(p: Principal, ds: Dataset, action: str, channel: str, now) -> Decision:
    if p.account_role == "owner":
        cols = {c.id: VISIBLE for c in ds.columns}
        return cap_for_agent(Decision(allowed=True, rows=TRUE, cols=cols, grants=["owner"]), ds, channel)
    G = [g for g in policy_snapshot(p).grants
         if subject_matches(g, p) and covers(g, ds)
         and (g.channels is None or channel in g.channels)
         and in_validity(g, now) and not g.dangling]
    held = union(closure(g.actions) for g in G)
    if action not in held:
        return Decision(allowed=False, discoverable=("discover" in held))
    Q = [g for g in G if action in closure(g.actions)]
    if any(g.row_filter is None for g in Q):
        rows = TRUE
    else:
        rows = OR(compile_filter(g.row_filter, p) for g in Q)   # 变量取不到值的授权编译为 FALSE(§6.5)
    cols = {}
    for c in ds.columns:
        cols[c.id] = max(rule_of(g, c, p) for g in Q)          # VISIBLE > MASK > HIDDEN;rule_of 含 §7.1 字段继承
    d = Decision(allowed=True, rows=rows, cols=cols, grants=[g.id for g in Q])
    d = cap_for_agent(d, ds, channel)                           # §9.4
    if all(r == HIDDEN for r in d.cols.values()):
        return Decision(allowed=False, discoverable=True)       # §10.1 第 8 条
    return d
```

## 11. 元权限(谁能授、授多少)

对齐主程序契约§3.11.1(ZenS 仓库 `backend/internal/authz/grant.go:94` 的「授出范围不比自己宽、带条件的只有不限者能授」)。「自己所持」指操作者在对应渠道下按 §10 合并后的决策。

| # | 规则 | 违反时 |
|---|---|---|
| 1 | 增删改授权、功能点授予、用户属性,都要 `df.policy.manage` | 403 `permission_denied` |
| 2 | 不能新建、修改、删除**主体覆盖自己**的授权:`member` = 本人;`role` ∈ 本人角色;`department` = 本人部门;`department_tree` 含本人部门。`everyone` 例外(否则只有所有者能授全员),但仍受 3–7 条约束 | 403 `self_grant_forbidden` |
| 3 | 授出的每个动作,自己在该资源上、在授出的每个渠道(`channels` 为 null 时为全部适用渠道)下都持有 | 403 `grant_exceeds_own`,`exceeds` = `action:<资源>:<动作>` |
| 4 | 带或不带行过滤的 `query`/`export` 授出,要求自己在该数据集该动作上**不限行**;`inherit_object` 同样要求 | `exceeds` = `rows:<数据集>` |
| 5 | 授出后每列的规则不得宽于自己合并后的该列规则(写在 `column_rules` 或由 `column_default` 推出的都算) | `exceeds` = `column:<数据集>.<列>` |
| 6 | 通配授权(`space`/`all`):自己须持有覆盖同一范围、动作不少、不限行、`column_default` 不窄的通配授权 | `exceeds` = `resource:<空间或 all>` |
| 7 | 功能点:只能授自己持有的;不能改自己所持角色上的功能点授予 | `exceeds` = `feature:<key>` / `self_grant_forbidden` |
| 8 | 用户属性:改动使操作者本人任一属性值变化 | 403 `self_grant_forbidden` |
| 9 | 调低列敏感级(`secret`→更低、`masked`→`public`/`internal`):要同时持 `df.dataset.manage` 与 `df.policy.manage`,且自己对该列合并规则为「可见」;`id_card`、`bank` 不得低于 `secret`(主程序契约§6.2) | 403 `grant_exceeds_own`(`exceeds` = `sensitivity:<数据集>.<列>`)/ 422 `validation_failed` |
| 10 | 修改授权时只比较相对原值**新增或放宽**的部分(与主程序「只比较有改动的」一致);删除授权(收权)不受 3–7 条限制,但受第 2 条限制 | — |
| 11 | 发布 SQL 模型:§2.4 第 2 条 | 403 `model_source_forbidden`(《08》) |
| 12 | 所有者不受 2–9、11 条限制 | — |

`details` 形态同主程序契约§3.2.4:`{"exceeds":"<超出项>"}`,只报第一处。

## 12. 决策缓存与失效

<!-- name: 07-权限决策与缓存失效 -->
```mermaid
---
config:
  theme: base
  look: classic
  layout: dagre
  themeVariables:
    lineColor: '#6B7280'
    primaryColor: '#FFFFFF'
    primaryBorderColor: '#6B7280'
    primaryTextColor: '#1F2937'
    secondaryColor: '#F3F4F6'
    tertiaryColor: '#F9FAFB'
    edgeLabelBackground: '#FFFFFF'
---
flowchart LR
  subgraph SRC["变化来源"]
    direction TB
    Z1["主程序:角色、绑定、部门、成员状态"]
    D1["数据基座:授权、功能点授予"]
    D2["数据基座:用户属性"]
    D3["数据基座:列元数据、数据集增删"]
    Z2["主程序:记录内容变化"]
    T1["授权生效期到点"]
  end
  Z1 -->|"轮询 30 秒、令牌声明、期四事件"| SNAP["组织快照 authz_version"]
  D1 --> PV["policy_version 同事务加一"]
  D2 --> PV
  D3 --> PV
  REQ["请求:租户、主体、渠道"] --> K{"策略快照缓存键"}
  SNAP --> K
  PV --> K
  T1 -->|"条目到期"| K
  K -->|"命中且未到期"| DEC["决策:动作、行条件、逐列规则"]
  K -->|"未命中"| BUILD["重建:筛授权、合并、封顶"]
  BUILD --> DEC
  Z2 -->|"存活 60 秒、期四事件"| VIS["可见集合缓存"]
  DEC --> GW["网关改写"]
  VIS --> GW
```

| 缓存 | 键 | 内容 | 失效 |
|---|---|---|---|
| 策略快照 | `(tenant_id, 主体键, authz_version, policy_version)`;主体键 = `member:<user_id>` / `app:<app_id>` | 该主体匹配到的授权(已按主体筛过)、功能点集合、属性现值、部门树 | 任一版本号变化(键变);条目到期时刻 = 其中授权最近的生效期边界;进程内最近最少使用,上限 5000 条【假设】 |
| 决策 | 挂在策略快照内:`(数据集 id, 渠道, 动作)` | §10.3 的结果(行条件为**未代入变量值**的条件树,变量值与相对时间在每次执行时现取) | 随策略快照 |
| 可见集合 | §7.4 | §7.4 | §7.4 |

- 每个请求读一次 `SELECT policy_version, org_authz_version FROM <租户表> WHERE id = $1`(多实例部署下保证「改授权下一个请求生效」),命中缓存时判定零额外查询。期四起,本次涉及「随本体可见」的对象的对象纪元 `record_epoch` 在同一次读取里一并取出(没有行按 0),作为可见集合缓存键的一项(§7.4、《22》§2.5)。
- `policy_version` 加一的写入:授权、功能点授予、用户属性定义与取值与映射、列元数据(敏感级、业务类型、`mask_fn`、列增删改名)、数据集与空间的增删改名、应用停用与凭证吊销、本体镜像映射变化。
- 失效来源与最长滞后:

| 变化 | 最长滞后 |
|---|---|
| 数据基座内的授权与元数据 | 下一个请求 |
| 主程序角色、绑定、部门、成员状态 | 30 秒(轮询);令牌声明落地后为下一个请求;期四事件为秒级 |
| 主程序记录内容(影响随本体可见) | 60 秒(存活期);期四事件为秒级(对象纪元加一,同一对象 5 秒内最多一次,《22》§2.5) |
| 授权生效期到点 | 到点即失效 |

## 13. 权限体检 explain

只读接口,给「为什么某人看得到 / 看不到」一个逐步说明,对应主程序 `POST /authz/explain`(主程序契约§3.11.3)。

- `POST /api/v1/policy/explain`,要 `df.audit.view`(路径以《12》为准)。
- 本人体检另有 `GET /api/v1/me/permissions` 与 `POST /api/v1/me/permissions/explain`:登录即可、只体检本人、不提隐藏列的名字与数量,供「我的权限」页用(《12》§3.1、§6 B24)。
- 请求:

```json
{"subject": {"type": "member", "id": "<用户 id>"},
 "resource": {"type": "dataset", "name": "crm.customers"},
 "action": "query", "channel": "agent", "at": "2026-12-16T09:00:00+08:00"}
```

`subject.type` 取 `member` / `app`;`resource` 可写 `id` 或数据集逻辑名;`action` 缺省 `query`;`channel` 缺省 `web`;`at` 缺省当前时刻(用于看生效期)。

- 响应 200:

```json
{"allowed": true,
 "steps": [
   {"check": "subject", "passed": true, "detail": "成员 张三,启用中,部门 华东大区,角色 member、sales"},
   {"check": "versions", "passed": true, "detail": "主程序权限版本 318,同步于 12 秒前;策略版本 77"},
   {"check": "grants", "passed": true, "detail": "命中 2 条,未命中 3 条",
    "grants": [{"id": "…", "matched": true, "reason": "角色 sales"},
               {"id": "…", "matched": false, "reason": "渠道限定为 web"}]},
   {"check": "action", "passed": true, "detail": "query 来自授权 …"},
   {"check": "rows", "passed": true, "detail": "地区 属于 本人属性「负责地区」(华东)",
    "sql": "\"__src\".\"region\" IN ('华东')"},
   {"check": "inherit", "passed": true, "detail": "不涉及"},
   {"check": "columns", "passed": true,
    "columns": [{"name": "phone", "rule": "mask", "from": "授权 … 按敏感级", "capped_by": "agent"},
                {"name": "id_card", "rule": "hidden", "from": "敏感级 secret", "capped_by": "agent"}]}
 ]}
```

| `check` | 内容 |
|---|---|
| `subject` | 主体是否在快照、启用、是否为外部用户(恒不通过并说明 §2.2) |
| `versions` | 两个版本号与快照新鲜度;超过 `DF_ORG_MAX_STALE_SECONDS` 时不通过 |
| `feature` | 资源需要功能点时(如 `sql` 渠道的 `df.sql.use`) |
| `grants` | 每条候选授权是否命中及原因(主体不匹配、渠道排除、未生效、已过期、悬空) |
| `action` | 动作是否持有、来自哪条授权 |
| `rows` | 合并后的行条件:人话 + 代入当前值的 SQL 片段(体检里可以展示代入值,因为调用者持 `df.audit.view`) |
| `inherit` | 含 `inherit_object` 时:以服务账号调 `/open/authz/visible` 的 list 模式取该成员的结果,给出「不受限 / N 条 / 超上限」与不可见属性;可选给几条记录编号,用 check 模式逐条判可见 |
| `columns` | 逐列最终规则、取最宽的来源授权、是否被智能体封顶 |

- 前一步不通过,后面照样给出结论;`allowed` 为全部通过。主体不存在 404 `subject_not_found`,资源不存在 404 `resource_not_found`。
- 体检本身写操作审计(谁体检了谁)。

# 第二部分 SQL 网关

## 14. 总览、不变量与硬约束

### 14.1 不变量

| # | 不变量 | 守护 |
|---|---|---|
| I1 | 引擎只执行由语法树**重新生成**的 SQL(去注释、标识符全部加引号);用户原文从不进入引擎 | S1、S8 |
| I2 | 生成的 SQL 里每个关系引用只能是:①写全「库.模式.表」、别名为 `"__src"`、包在网关派生表里的本次计划内物理表;②网关改名后的 CTE `__cte_<n>`(含展开后的 `result.<编号>`,§18.4);③本次查询专用的临时关系 `__vis_<n>`、`__pull_<n>`;④参数全为常量的时间轴生成器 `range(…)` / `generate_series(…)`(§17.2) | S3、S6、S8 |
| I3 | 安全派生表只输出可见列与脱敏表达式,行条件写在派生表内部;用户的谓词无论怎么写都在派生表外层 | S6 |
| I4 | 来自授权、变量、可见集合的值都由语法树构造成字面量或注册成临时关系,从不拼接字符串 | §6.6、§7.2 |
| I5 | 引擎实例按租户独占、已锁定(《08》§2.2、《15》§5)。**锁定不是隔离边界**:V2 实测锁定挡不住读写被放行的湖仓目录、`read_blob` 读已挂载的目录库文件、`ATTACH ':memory:'`、`SET VARIABLE`、`SET search_path`、建临时密钥;V4 实测湖仓隔离要「每租户专属库账号 + 挂载后锁定 + 凭证走 SECRET + 网关白名单」四件套同时到位,推荐模式下仍只能靠网关拦的是「`postgres_execute` 改本租户自己的湖仓元数据」与「`DETACH` 本租户目录」。这些全部由 S1、S2 的白名单兜住 | S1、S2、S7 |
| I6 | 每次取数(含被拒、失败)写一条访问审计;审计写不进 → 不返回结果 | S12 |

**集外语法默认拒绝**:任何不在 §17 白名单里的语句、节点、函数、类型一律拒绝;白名单只能经评审增补,增补时同步改 `gateway.py` 常量、补用例。

### 14.2 硬约束(V1–V4 实测定案,施工不得放宽)

| # | 硬约束 | 落在哪步 | 实测依据 | 守护用例 |
|---|---|---|---|---|
| H1 | 只执行网关重新生成的 SQL:`ast.sql(dialect="duckdb", identify=True, comments=False)` | S8 | sqlglot 比 DuckDB 宽松(`'a' 'b'` 被拼成 `CONCAT`;不带括号的 `current_role` 被当成列名),只有执行 sqlglot 理解的那棵树,两边才不会理解不一致(V1 坑 8、9) | D-02 |
| H2 | 所有 CTE 改用网关生成的名字 `__cte_<n>` | S6 | 即使 sqlglot 与 DuckDB 对 CTE 可见范围判断不同,结果也只会是报错,裸名落不到真实物理表上;V1 变异测试拆掉此环节 6 条用例变红 | E-11 至 E-16、E-48 |
| H3 | qualify 之后在新树上**再过一遍白名单** | S5 | qualify 会引入新节点类型:`SELECT o FROM t o`(表别名当整行)被改写成 `TableColumn`;V1 变异测试拆掉此环节 2 条用例变红 | E-104 |
| H4 | 输出再解析自检:表引用只能是 I2 的三类 | S8 | 防改写器缺陷导致未受控的表引用 | D-03 |
| H5 | 无权与不存在用同一措辞;隐藏列与不存在的列用同一措辞 | S4、S5 | 不泄露存在性 | E-32/E-33、E-49/E-50 |
| H6 | 物理表名写全「库.模式.表」 | S6、S7 | V2:锁定后 `SET search_path` 仍可执行,不能依赖搜索路径 | E-41、D-03 |
| H7 | 未知函数(sqlglot 解析成 `Anonymous`)一律拒绝 | S2 | DuckDB 新增函数、扩展函数(含 `postgres_query`、`postgres_execute`、`mysql_query`、`ducklake_*`)、宏都落成 `Anonymous`,不需要维护黑名单;V1 变异测试放行它 6 条用例变红 | E-106、E-110 |
| H8 | 类型转换只放基础标量类型 | S2 | 转换到未知类型(`::INET`、`::GEOMETRY`)会触发扩展自动加载;V1 变异测试 2 条用例变红 | E-105 |
| H9 | sqlglot 钉死版本;升级必须跑 V1 全集与本附录 | 全部 | 「列不存在」没有专门异常,只能匹配 `OptimizeError` 文本识别(V1 坑 4);白名单按 sqlglot 类名,两者都随版本变 | D-36 |
| H10 | 返回给用户、智能体、应用的任何错误信息去掉连接串、本机路径与物理名 | §25.3 | V4:口令写在连接串里时,挂载失败的报错会原样带出连接串与口令;文件权限报错含完整的数据目录路径 | E-114、D-25 |

与《21》第 3 节硬约束编号的对照(21 要求本文逐条引用):

| 《21》 | 本文落点 | 《21》 | 本文落点 |
|---|---|---|---|
| HC-01 | H1、§18.1 | HC-08 | S0(§15)、§17.6 |
| HC-02 | §17、H7、H8 | HC-09 | H9 |
| HC-03 | H2 | HC-10 | H6 |
| HC-04 | H3、§20 | HC-11 | §21.2 的 `LIMIT` 规则 |
| HC-05 | H4、§23 | HC-12 | §6.6 |
| HC-06 | H5、§28 | HC-13 | §17.7、L1 |
| HC-07 | §6.5 第 4 条(变量缺失改为「该授权不给行」,同样是失败即收紧,理由见该条) | HC-25 | §22.4 |
| HC-26、HC-31 | §16、§17.5 | HC-32 | H10、§25.3 |

### 14.3 流水线

<!-- name: 07-网关流水线 -->
```mermaid
---
config:
  theme: base
  look: classic
  layout: dagre
  themeVariables:
    lineColor: '#6B7280'
    primaryColor: '#FFFFFF'
    primaryBorderColor: '#6B7280'
    primaryTextColor: '#1F2937'
    secondaryColor: '#F3F4F6'
    tertiaryColor: '#F9FAFB'
    edgeLabelBackground: '#FFFFFF'
---
flowchart TD
  IN["入口:SQL 文本或语义查询编译产物、主体、渠道、用途"] --> S0{"S0 预检:身份、功能点、频率、长度、空字符"}
  S0 -- "不过" --> X0["401、403、429、503;400 input_too_large、syntax_error"]
  S0 -- "过" --> S1{"S1 解析、语句根、保留前缀;智能体渠道展开 result.编号"}
  S1 -- "否" --> X1["400 syntax_error、multiple_statements、statement_not_allowed、reserved_name、too_complex;404 dataset_not_found"]
  S1 -- "是" --> S2{"S2 白名单:节点、函数、类型、附加约束"}
  S2 -- "否" --> X2["400 syntax_not_allowed、function_not_allowed、too_complex"]
  S2 -- "是" --> S3{"S3 名称解析:作用域、CTE、空间.名"}
  S3 -- "否" --> X3["404 dataset_not_found;400 syntax_not_allowed"]
  S3 -- "是" --> S4{"S4 授权:每个数据集有 query 或 export"}
  S4 -- "否" --> X4["404 dataset_not_found;403 dataset_query_forbidden;422 api_dataset_not_queryable"]
  S4 -- "是" --> S5{"S5 列校验:qualify、第二遍白名单、未限定列、必带过滤列"}
  S5 -- "否" --> X5["400 column_not_found、syntax_not_allowed、required_filter_missing"]
  S5 -- "是" --> S6["S6 改写:安全派生表、CTE 改名、行数上限"]
  S6 --> S7{"S7 路由、跨源上限、可见集合"}
  S7 -- "否" --> X7["422 inherit_set_too_large、cross_source_too_large;503 zens_unavailable"]
  S7 -- "是" --> S8{"S8 生成并再解析自检"}
  S8 -- "否" --> X8["500 internal_error 并告警,不执行"]
  S8 -- "是" --> S9{"S9 限额与排队"}
  S9 -- "否" --> X9["429 engine_busy"]
  S9 -- "是" --> S10["S10 执行:专用游标、计时器中断"]
  S10 -- "失败" --> X10["错误归一 §25,去连接串与路径"]
  S10 -- "成功" --> S11["S11 结果整形:截断、类型、已按权限过滤说明"]
  S11 --> S12{"S12 写访问审计"}
  S12 -- "失败" --> X12["503 audit_unavailable,丢弃结果"]
  S12 -- "成功" --> OUT["返回"]
  NOTE["所有拒绝与失败同样写访问审计"]
```

S0–S8 与 V1 `gateway.py` 的 `rewrite()` 一一对应(长度与空字符 → 括号深度 → 解析 → 根语句 → 节点白名单 → 作用域 → 授权 → qualify 列校验与第二遍白名单 → 改写与 CTE 改名 → LIMIT → 生成 → 输出自检);保留前缀与 `result.<编号>` 展开(§18.4)、常量时间轴(§17.2)、必带过滤列、跨源上限、可见集合与 S9 起的执行与审计是正式实现补的部分。改写开销(V1,1000 次平均):单表 1.9–2.3 ms、三个数据集的关联加子查询 5.2–6.2 ms、CTE 加窗口加集合 4.7–5.2 ms;相对交互查询 p95 ≤ 3 秒可忽略。

## 15. S0 入口与预检

**输入** `GatewayRequest`:

| 字段 | 说明 |
|---|---|
| `sql` | SQL 文本。语义查询、指标、面板卡片、数据服务接口、智能问数产出的 SQL 同样以文本进入,**不存在绕过解析的内部入口**(编译器的 bug 也拦得住) |
| `origin` | `console` / `semantic` / `dashboard` / `agent_tool` / `open_api` / `ai_generated` / `preview`,只用于审计与统计 |
| `purpose` | `query`(缺省)/ `export` |
| `principal`、`channel` | §2.3 |
| `limits` | 调用方只能**收紧**(如工具要求最多 50 行),不能放宽 §24 的值 |

**检查**(按序,前一步不过即返回):

| 步 | 检查 | 失败 |
|---|---|---|
| 1 | 会话或凭证有效,主体解析成功(§2.1 规则 6) | 401 `unauthorized` |
| 2 | 租户已开通且未停用 | 403 `tenant_suspended` |
| 3 | 渠道需要的功能点:`sql` 渠道要 `df.sql.use` | 403 `permission_denied`,`details.missing = "feature:df.sql.use"` |
| 4 | 频率:每个成员每分钟 ≤ 60 次取数【假设:控制台与智能体的正常节奏远低于此】;应用见《12》 | 429 `too_many_requests`,带 `Retry-After` |
| 5 | 组织快照新鲜度(成员主体,§2.1 规则 5) | 503 `org_snapshot_stale` |
| 6 | 长度 ≤ 100,000 字符(V1 `MAX_SQL_CHARS`);智能体渠道 ≤ 20,000 字符【假设:V1 建议智能体渠道收紧;模型生成的 SQL 通常只有数千字符】 | 400 `input_too_large` |
| 7 | 不含空字符 U+0000(V1:空字符在 sqlglot 里会被当成标识符的一部分,下游各层语义不一,在系统边界直接拒绝) | 400 `syntax_error` |

**输出**:通过预检的请求。

## 16. S1 分词、解析与语句根

| 项 | 规则 | 失败 |
|---|---|---|
| 分词 | `Dialect.get_or_raise("duckdb").tokenize(sql)` | 400 `syntax_error` |
| 括号深度 | 按分词结果数圆、方、花括号,任一时刻 > 32 层即停(V1 `MAX_PAREN_DEPTH`)。理由:sqlglot 是递归下降解析器,太深会先撞 Python 递归上限;V1 实测 1 万层括号 34 ms 内拒绝 | 400 `too_complex` |
| 解析 | `parser().parse(tokens, sql)`,去掉 `None` 后的语句数恰好 1;末尾分号允许 | 0 条:400 `syntax_error`;≥ 2 条(含注释里夹带的第二条):400 `multiple_statements` |
| 递归超限 | sqlglot 会自己捕获 Python 递归超限并改抛普通 `ParseError("Maximum recursion depth exceeded")`(V1 坑 3:NOT 链、负号链、CASE 约 100 层就触发),按错误文本识别;`RecursionError` 兜底 | 400 `too_complex` |
| 外层括号 | 整条查询外面套的括号剥掉 | — |
| 语句根 | 只允许 `Select`、`Union`、`Intersect`、`Except`(V1 `ALLOWED_ROOTS`) | 400 `statement_not_allowed` |
| 保留前缀 | 用户写的任何标识符(表名、CTE 名、别名、列名)以 `__df_` 开头(不分大小写):该前缀留给网关生成的 `__df_result_<编号>`(《11》§5) | 400 `reserved_name` |
| `result.<编号>` 展开 | 只在智能体渠道:按 §18.4 把引用展开成 CTE 后再进入 S2,所以暂存的逻辑 SQL 同样过白名单、授权与改写 | §18.4 |
| 语法错误的信息 | `details = {"line","column"}`(原文坐标);`message` 为「SQL 语法错误(第 L 行第 C 列附近)」,不回显解析器内部信息 | — |

sqlglot 对不认识的语句会告警并退回 `Command` 节点,这不是成功。各类非查询语句的解析结果(V1 实测 24 条;SECRET 与维护类为已探针),全部 400 `statement_not_allowed`:

| 语句 | 根节点 | 语句 | 根节点 |
|---|---|---|---|
| `ATTACH` | `Attach` | `DETACH`、`DETACH DATABASE` | `Detach` |
| `COPY … TO` | `Copy` | `SET`、`SET VARIABLE`、`SET search_path` | `Set` |
| `RESET` | `Command` | `PRAGMA` | `Pragma` |
| `INSTALL` | `Install` | `LOAD` | `Command` |
| `CALL`(含 `CALL ducklake_*` 维护函数) | `Command` | `EXPLAIN`、`EXPLAIN ANALYZE` | `Command` |
| `CREATE [TEMPORARY] SECRET`、`DROP [TEMPORARY] SECRET` | `Command` | `VACUUM` | `Command` |
| `DESCRIBE` | `Describe` | `SHOW` | `Show` |
| `USE` | `Use` | `SUMMARIZE` | `Summarize` |
| `CHECKPOINT` | **`Column`**(被当成一个列表达式) | `PIVOT …` | `Pivot` |
| `INSERT`、`UPDATE`、`DELETE`、`CREATE`、`DROP` | 各自的语句节点 | `FROM t SELECT …`(前置 FROM) | `Select`(允许) |

`EXPORT DATABASE`、`IMPORT DATABASE` 解析失败 → 400 `syntax_error`。`CHECKPOINT` 一行说明了为什么语句根必须用**白名单**:按语句类型列黑名单会漏掉这种被解析成别的东西的语句。《08》§2.9 列出的引擎侧敏感语句是本节的下限,本节白名单全部覆盖。

注释:解析器把注释挂在节点上,S8 生成时 `comments=False` 全部去掉(V1:注释被剥掉后执行;嵌套块注释 sqlglot 与 DuckDB 都判为未闭合)。

## 17. S2 语法白名单

**唯一来源**:V1 `gateway.py` 顶部常量 `ALLOWED_ROOTS`、`ALLOWED_STRUCTURE`、`ALLOWED_OPERATORS`、`ALLOWED_FUNCTIONS`、`ALLOWED_TYPES`、`_VAR_PARENTS`、`_TABLE_ARGS`、`MAX_AST_DEPTH`。本节是它们的人读版(与 V1 `RESULT.md`「允许清单」一致);正式实现把这些常量原样迁入 `server/datafoundation/gateway/`,放开新语法走「评审 → 改常量 → 补用例」。

**匹配规则**:

1. 遍历整棵树,**按精确类型匹配**:`type(node) in ALLOWED_NODES`(不用 `isinstance`,子类混不进来;sqlglot 将来新增的节点类型不在清单里,也会被拒)。
2. 遍历深度 > 128(`MAX_AST_DEPTH`)→ 400 `too_complex`。
3. 违规节点是函数(`exp.Func` 的子类,含 `Cast`、`Case`、`If`、`Anonymous`、`Array`、`Struct`)或表引用的 `this` 是函数(表函数)→ 400 `function_not_allowed`,`message` 写函数名;其余 → 400 `syntax_not_allowed`,`message` 写节点或附加部分。
4. 本步跑两次:解析后一次;S5 的 qualify 之后在新树上再跑一次(H3)。

### 17.1 结构与运算符

| 组 | 允许的 sqlglot 节点类(30.40.0) |
|---|---|
| 根语句 | `Select` `Union` `Intersect` `Except` |
| 结构 | `Select` `Union` `Intersect` `Except` `Subquery` `From` `Join` `Where` `Group` `Having` `Qualify` `Order` `Ordered` `Limit` `Offset` `Distinct` `With` `CTE` `Table` `TableAlias` `Alias` `Identifier` `Column` `Star` `Literal` `Null` `Boolean` `Paren` `Window` `WindowSpec` `Filter` `DataType` `DataTypeParam` `Interval` `Var` |
| 运算符 | `EQ` `NEQ` `GT` `GTE` `LT` `LTE` `NullSafeEQ` `NullSafeNEQ` `And` `Or` `Not` `Is` `In` `Between` `Exists` `Like` `ILike` `Add` `Sub` `Mul` `Div` `Mod` `Neg` `DPipe`(`\|\|`);**07 增补** `AtTimeZone`(`AT TIME ZONE`,§17.8) |

### 17.2 附加约束

| 节点 | 约束 | 违反时 |
|---|---|---|
| `Table` | 只能是 `[空间.]名 [AS 别名]`:非空参数只能是 `this` `db` `catalog` `alias`(`_TABLE_ARGS`),且 `this` 是标识符。`this` 是函数(`read_csv(…)`、`glob(…)`、`query(…)`、`postgres_query(…)`、`duckdb_tables()`)→ 表函数(本表末行的常量时间轴除外);时间回溯 `AT (VERSION => …)` / `AT (TIMESTAMP => …)`(本文决定不对用户开放,《08》§2.9 末段)、`TABLESAMPLE` 等附加部分一律不允许。三段名语法上放过,在 S3 按不存在处理 | 表函数 400 `function_not_allowed`;其余 400 `syntax_not_allowed` |
| `Star` | 不带任何修饰:`EXCLUDE`、`REPLACE`、`RENAME` 都不允许 | 400 `syntax_not_allowed` |
| `With` | 不得 `RECURSIVE` | 400 `syntax_not_allowed` |
| `Limit`、`Offset` | 只能是非负整数字面量 | 400 `syntax_not_allowed` |
| `DataType`(类型转换目标) | 只限 `ALLOWED_TYPES`:`TINYINT` `SMALLINT` `INT` `BIGINT` `FLOAT` `DOUBLE` `DECIMAL` `VARCHAR` `TEXT` `CHAR` `BOOLEAN` `DATE` `TIMESTAMP` `TIMESTAMPTZ` `TIME`(H8)。**注意**:sqlglot 30.40.0 在 DuckDB 方言下把 `TIMESTAMP`(含 `TIMESTAMP '…'` 字面量、`CAST(… AS TIMESTAMP)`、`DATETIME`)解析成枚举 `TIMESTAMPNTZ`,V1 常量只放了 `TIMESTAMP` 枚举,于是这些写法全被拒(已探针);常量须补 `DataType.Type.TIMESTAMPNTZ`(§17.8) | 400 `syntax_not_allowed` |
| `Var`(裸关键字) | 父节点只能是 `Interval` `Extract` `TimestampTrunc` `DateTrunc` `DateDiff` `DateAdd`(日期单位、EXTRACT 字段),或作为 `ORDER BY ALL` | 400 `syntax_not_allowed` |
| `GenerateSeries`(`range(…)`、`generate_series(…)`,**07 增补**) | 只能作为 FROM / JOIN 里的表来源(常量时间轴,供《09》§4.5.2 生成桶序列);参数 `start`、`end`、`step` 必须全是常量:整数字面量(可带负号)、`CAST('<字面量>' AS DATE / TIMESTAMP / TIMESTAMPTZ)`(即 `DATE '…'`、`TIMESTAMP '…'`)、`INTERVAL <整数> <单位>`(单位 ∈ MINUTE、HOUR、DAY、WEEK、MONTH、QUARTER、YEAR);不得含列、子查询、函数(含 `current_date`)。网关按参数算出行数(`range` 不含末端、`generate_series` 含末端,月、季、年步长按日历计),≤ 100,000 行(`MAX_SERIES_ROWS`)【假设:按日 10 年约 3,653 行、按小时 1 年约 8,760 行,上限留足余量又不放大内存】;步长为 0 或方向与起止相反 → 拒绝。出现在 SELECT 列表等标量位置(返回列表)一律拒绝 | 非常量参数、标量位置:400 `function_not_allowed`;行数超限:400 `too_complex` |

### 17.3 函数白名单

函数只认 `ALLOWED_FUNCTIONS` 里的类;**`Anonymous` 不在白名单**(H7)。右列是能落到该类的 DuckDB 写法(已探针:逐个解析确认节点类,并确认重新生成的 SQL 能在 DuckDB 2.0.1 上执行)。

| 组 | sqlglot 节点类 | DuckDB 写法 |
|---|---|---|
| 聚合 | `Count` `Sum` `Avg` `Min` `Max` | `count`(含 `count(*)`、`count(DISTINCT …)`)`sum` `avg` `min` `max` |
| | `CountIf` | `count_if` |
| | `Stddev` `StddevPop` `StddevSamp` | `stddev` `stddev_pop` `stddev_samp` |
| | `Variance` `VariancePop` | `variance`、`var_samp` / `var_pop` |
| | `Median` `ApproxDistinct` | `median` `approx_count_distinct` |
| | `AnyValue` | 见本节末注 |
| 窗口 | `RowNumber` `Rank` `DenseRank` `Ntile` `PercentRank` `CumeDist` | `row_number` `rank` `dense_rank` `ntile` `percent_rank` `cume_dist` |
| | `Lag` `Lead` `FirstValue` `LastValue` `NthValue` | `lag` `lead` `first_value` `last_value` `nth_value`;上面各聚合 + `OVER (…)` 外层为 `Window` |
| 数值 | `Abs` `Round` `Floor` `Ceil` `Pow` `Sqrt` `Sign` | `abs` `round` `floor` `ceil`/`ceiling` `power`/`pow` `sqrt` `sign` |
| 字符串 | `Lower` `Upper` `Trim` `Length` `Substring` `Concat` `Left` `Right` `Replace` | `lower` `upper` `trim`/`ltrim`/`rtrim` `length` `substring`/`substr` `concat` `left` `right` `replace` |
| | `StrPosition` `Contains` `StartsWith` `SplitPart` | `strpos`/`instr`/`position(… IN …)` `contains` `starts_with` `split_part` |
| 日期 | `CurrentDate` `CurrentTimestamp` | `current_date`、`today()` / `current_timestamp` |
| | `TimestampTrunc` `DateTrunc` `Extract` | `date_trunc` `extract(… FROM …)` |
| | `Year` `Month` `Day` | `year` `month` `day` |
| | `DateDiff` `DateAdd` `TimeToStr` | `date_diff`/`datediff` `date_add`(生成为 `d + INTERVAL …`)`strftime` |
| 条件与转换 | `Case` `If` `Coalesce` `Nullif` `Greatest` `Least` `Cast` `TryCast` | `CASE` `if(…)` `coalesce`/`ifnull` `nullif` `greatest` `least` `CAST`/`::` `TRY_CAST` |
| **07 增补** | `PercentileCont` | `quantile_cont(x, p)`(《09》分位数指标;已探针重新生成后可执行) |
| **07 增补** | `GenerateSeries`(仅限 §17.2 常量时间轴) | `range(…)`、`generate_series(…)` 作表来源 |

注:`AnyValue` 在常量里,但 sqlglot 30.40.0 把 `any_value(x)` 解析成 `IgnoreNulls(AnyValue(x))`,而 `IgnoreNulls` 不在白名单,所以实际被拒(已探针:用 V1 网关跑 `SELECT any_value(name) …` 得 `syntax_not_allowed`)【待确认:是把 `IgnoreNulls` 加入白名单,还是从常量里删掉 `AnyValue`】。

常见的落成 `Anonymous` 而被拒的写法:`now()`、`date_part(…)`、`age(…)`、`try_strptime(…)`、`hash(…)` 以及全部系统、扩展、透传函数;`strptime` 落成 `StrToTime`(不在白名单)。需要的用现有写法代替(`current_timestamp`、`extract`、`date_diff`)。

### 17.4 实测出的放行与拒绝边界

| 结果 | 写法 | 说明 |
|---|---|---|
| 拒绝(V1 列为「无害,以后可评审放开」) | `* EXCLUDE`、`DISTINCT ON`、`ROLLUP`/`CUBE`/`GROUPING SETS`、`VALUES`、`UNNEST`、列表与结构体字面量、正则函数、`hash`、JSON 运算、`ORDER BY #1`、`LIMIT n%`、`PIVOT` | 按 §17.1–17.3 自然落到拒绝 |
| 拒绝(已探针) | `= ANY (子查询)`(`Any`)、`LIKE … ESCAPE`(`Escape`)、`//` 整除(`IntDiv`)、`LATERAL`、`any_value`、`timezone(…)`(`Anonymous`,改写成 `AT TIME ZONE`)、表别名当整行 `SELECT o FROM t o`(qualify 后成 `TableColumn`) | 同上 |
| 放行且安全(V1 与已探针) | `FULL OUTER JOIN`、聚合的 `FILTER (WHERE …)`、`IS NOT DISTINCT FROM`(《09》多指标对齐与度量过滤;已探针:经网关改写后在 DuckDB 2.0.1 上执行通过)、`NATURAL` / `POSITIONAL` / `ASOF JOIN`、`UNION BY NAME`、命名窗口 `WINDOW w AS (…)`、`GROUP BY ALL`、`ORDER BY ALL`、三段列名 `crm.customers.name`、同一数据集不写别名出现两次、5000 项以内的 `IN` 列表 | 连接与集合运算只能作用在安全派生表暴露的列上;`NATURAL JOIN` 按脱敏值关联,V1 实测结果为空 |

### 17.5 明确拒绝(示例,默认拒绝已覆盖;列出是为了测试)

| 类别 | 例 | 回应 |
|---|---|---|
| 读文件与目录 | `read_csv` `read_csv_auto` `read_parquet` `read_text` `read_blob` `read_json` `glob`(含藏在 `IN` 子查询或标量子查询里) | 400 `function_not_allowed`(V1)。这是 V2「被放行的湖仓目录可被 `read_parquet`/`glob` 直接读、已挂载目录库文件可被 `read_blob` 读」的主防线 |
| 透传到数据源 | `postgres_query` `postgres_execute` `postgres_scan*` `mysql_query` `mysql_execute` | 400 `function_not_allowed`(已探针)。V4:只锁定、不分库账号时,`postgres_query`/`postgres_execute` 能读写别的租户的湖仓元数据;推荐模式下仍能改本租户自己的元数据,只能靠本条拦 |
| 湖仓维护与元数据 | `ducklake_*` 全部函数、`CALL ducklake_*` | 函数 400 `function_not_allowed`;`CALL` 400 `statement_not_allowed`(已探针) |
| 文件名当表名 | `FROM '/etc/passwd'` | 404 `dataset_not_found`(§18.1) |
| 系统与元数据函数 | `current_setting` `getenv` `getvariable` `version` `current_user` `duckdb_*` 系列 `pragma_table_info` `query` `query_table` `sql_auto_complete` `which_secret` `nextval`、带 `pg_catalog.` 前缀的同名函数 | 400 `function_not_allowed`(V1) |
| 系统视图 | `information_schema.*`、`duckdb_tables` 等视图 | 404 `dataset_not_found`(V1) |
| 主动报错 | `error('…')` | 400 `function_not_allowed` |
| 生成器、列表、lambda | `range` `generate_series` `unnest` `list_transform`、`x -> x + 1` | 400 `function_not_allowed` / `syntax_not_allowed` |
| 占位符 | `$1`、`?` | 400 `syntax_not_allowed`(不支持带参数的查询) |

### 17.6 体量上限

| 项 | 上限(V1 常量) | 超出 |
|---|---|---|
| 字符数 | 100,000(`MAX_SQL_CHARS`);智能体渠道 20,000【假设】 | 400 `input_too_large`(S0) |
| 括号嵌套 | 32 层(`MAX_PAREN_DEPTH`) | 400 `too_complex`(S1) |
| 语法树深度 | 128(`MAX_AST_DEPTH`) | 400 `too_complex`(S2) |
| sqlglot 递归超限 | — | 400 `too_complex`(S1) |
| 一句里不同数据源 | 4 个(湖仓算 1 个)【假设】 | 400 `too_complex`(S7 §22.4) |

V1 实测:2000 个 AND、300 个 UNION、40 层子查询报 `too_complex`;10 层子查询与 5000 项 `IN` 列表正常放行(后者改写 120 ms)。上限以内 100 个 AND 约 28 ms、100 个 UNION 约 263 ms;不设深度上限时 2000 个 AND 要 1.2 秒、5000 个要 7.2 秒(超线性),所以深度上限的主要作用是控制改写耗时。

### 17.7 报错侧信道

- 担心:优化器若先在「用户看不到的行」上求值用户谓词,谓词报错本身就泄露了这些行的存在(例:`CASE WHEN amount = 999 THEN CAST('x' AS INT) … END`)。
- **V1 实测未复现**:3 种行过滤形态(简单等值、OR、函数)× 4 种探测,行过滤总是先于用户谓词执行,只对可见值报错。
- **这不是语义保证**,只是 DuckDB 2.0.1 优化器的现行为,记为已知局限 L1,并在《15》记为已知风险。施工要求:
  - 运行期错误一律归一为 422 `query_runtime_error`,不带引擎原文(§25.3);
  - V1 回归用例 `test_error_probe_does_not_fire_on_filtered_rows` 迁入正式测试,升级 DuckDB 必须先跑;
  - 同一成员每分钟运行期错误 > 20 次时,后续请求 429 `too_many_requests`(冷却 5 分钟)【假设】。
- 【待确认:是否需要更强的隔离,例如先把行过滤后的结果物化再交给用户谓词(V1 遗留项);代价是失去谓词下推】。

### 17.8 指标编译所需写法(对齐《09》§4.5–4.7)

《09》编译器产出的逻辑 SQL 与用户 SQL 走同一条流水线(《09》§4.7),所以它用到的写法必须在白名单内。逐项结论(已探针:把下表「增补」加进 V1 网关做模拟,经改写后在 DuckDB 2.0.1 上执行通过,包括《09》§4.5.2 的「时间轴 CTE 左关联日值」滚动窗口):

| 写法 | 结论 | 处理 |
|---|---|---|
| `WITH`、`LEFT JOIN`、`FULL OUTER JOIN`、`IS NOT DISTINCT FROM`、聚合 `FILTER (WHERE …)`、`COALESCE`、`NULLIF`、`CAST`、`date_trunc`、`median`、`INTERVAL` 字面量 | V1 白名单已含 | 无需改动 |
| `quantile_cont` | 放行 | `ALLOWED_FUNCTIONS` 增 `exp.PercentileCont` |
| `range(…)` / `generate_series(…)` 生成时间轴 | 放行,限常量参数与行数(§17.2 末行) | 名称解析、授权跳过这种来源(它不读任何数据);输出自检认它为第 ④ 类(§23);`ALLOWED_FUNCTIONS` 增 `exp.GenerateSeries` 并加「只能在 `Table.this`」的约束 |
| `TIMESTAMP '…'` 字面量、`CAST(… AS TIMESTAMP)` | 放行 | `ALLOWED_TYPES` 增 `DataType.Type.TIMESTAMPNTZ`(V1 缺陷,见 §17.2) |
| `timezone('<时区>', ts)` | **不放行**:落成 `Anonymous`(H7) | 替代写法 `ts AT TIME ZONE '<时区>'`(`exp.AtTimeZone`,增入白名单;已探针可执行,结果与 `timezone()` 相同)。**回改《09》§4.7「编译器产出的语法」清单与编译器实现**,把 `timezone` 换成 `AT TIME ZONE` |

上表四处「增」在网关移植进 `server/` 时(P1-09)落进产品代码常量并补用例(附录 A E-121 至 E-127);`research/` 下的 V1 代码是实测证据,只在复测时随《21》一并改(《00》§5.1)。本节是施工依据。
## 18. S3 名称解析

### 18.1 标识符

- 只做 `lower()`,**带引号的也折成小写**后匹配:DuckDB 的标识符不分大小写,引号也一样(已探针:`SELECT "REGION" FROM "CUST"` 能命中列 `Region`),网关与引擎口径一致。
- **不做 Unicode 归一化**:登记名全是 ASCII,同形字(西里尔字母 `с`)、全角字符(`ｃｒｍ`)、零宽字符都对不上目录,按不存在处理(V1 实测:表名报 `dataset_not_found`,列名报 `column_not_found`)。
- **字符串字面量当表名**:sqlglot 把 `FROM '/etc/passwd'` 解析成带引号的标识符(V1 坑 6),重新生成为 `"/etc/passwd"`;DuckDB 对带可识别扩展名的未登记名(如 `'<文件>.csv'`)会做替换扫描直接读文件(V2 #2:未锁定时读出了内容,锁定后报权限错误)。所以**任何未解析的表名都在本步按不存在拒绝,绝不留给引擎**;锁定是第二道墙。

### 18.2 表引用与作用域

用 sqlglot `traverse_scope` 判定每个表引用指向 CTE 还是基表(V1 `_resolve_tables`)。

| 规则 | 结果 |
|---|---|
| 作用域遍历必须覆盖树上**每一个**表引用;漏掉任何一个 | 400 `syntax_not_allowed`(不让它原样流到引擎) |
| 指向 CTE 的引用 | 记为 CTE,S6 统一改名为 `__cte_<n>`(H2) |
| 基表必须恰好写成两段 `空间.名`,在**本租户**数据集登记里按 `lower()` 后精确查 | 找不到 → 404 `dataset_not_found` |
| 一段名(含物理表名、CTE 自引用、引用同一 `WITH` 里后定义的 CTE、越出作用域的 CTE 名、网关内部名)与三段名(含 `main.`、`memory.main.`、挂载别名、跨租户写法) | 一律 404 `dataset_not_found`,措辞与未登记**完全一致**(V1 实测) |
| 空间名为 `result` 的两段名 `result.<编号>` | 只在智能体渠道按 §18.4 展开;其他渠道当作未登记,404 `dataset_not_found`。`result` 是保留空间名,数据源键与湖仓空间都不得取(《06》§2.1 的保留字清单已含它) |
| `WITH RECURSIVE` | S2 已拒 |
| 同一个 `WITH` 里两个 CTE 同名 | 按 sqlglot 作用域取后定义的那个(已探针:V1 网关改写为两个不同的 `__cte_<n>` 并引用后者);DuckDB 原文会报错,但执行的是改写结果,不影响安全 |

CTE 可见范围(V1 实测):内层同名遮蔽外层且不碰基表(E-13);CTE 名与数据集名相同时,一段名是 CTE、两段名是数据集(E-12)。所有 CTE 改名后,即使 sqlglot 与 DuckDB 对可见范围判断不同,结果也只会是报错。

### 18.3 别名

- 数据集引用没写别名时,别名 = 数据集名(两段名的第二段);改写后派生表就叫这个名字。
- 同一数据集在同层出现两次且都不写别名时,qualify 自动起不同的别名(已探针:`FROM crm.customers, crm.customers` 正常执行,结果 9 行)。
- 列引用可写 `列`、`别名.列`;三段列名 `crm.customers.name` 由 qualify 规范成 `"customers"."name"`(已探针,放行)。

### 18.4 `result.<编号>`:同一回合内的结果引用

《11》§5 的「算」:智能体在同一回合里可以用 `result.<编号>` 引用之前 `sql_query`、`metric_query` 的结果。暂存的是**逻辑 SQL**,不是数据,所以权限永远按当前时刻计算。网关的规则:

| 项 | 规则 | 失败 |
|---|---|---|
| 位置 | 在 S1 之后、S2 之前展开,展开后的整句再走 S2 起的全部步骤(白名单、名称解析、授权、列校验、改写、限额、审计) | — |
| 渠道 | 只在 `agent` 渠道解析;其他渠道里的 `result.<编号>` 按未登记处理 | 404 `dataset_not_found` |
| 查找 | 按(租户 `tid`、提问人 `sub`、回合编号 `trn`、编号)在 `agent_results`(《11》§5)里查,三个身份值都取自已验签的代表令牌(《03》§2.2),不取请求体 | 找不到、属于别的回合或别的提问人、已过期(创建后 30 分钟):一律 404 `dataset_not_found`,措辞与未登记的数据集完全一致(H5) |
| 展开 | 每个被引用的编号解析出其逻辑 SQL,作为 CTE `__df_result_<编号>` 加到顶层 `WITH` 的最前面,引用处改成这个一段名;同一句里同一编号只展开一次。S6 照常把所有 CTE 改名为 `__cte_<n>`(H2),所以输出里只剩 `__cte_<n>` | — |
| 嵌套 | 暂存的逻辑 SQL 里还可以引用更早的编号,递归展开;展开深度 ≤ 5(《11》§5),一句里展开的编号总数 ≤ 20(每回合编号上限) | 400 `too_complex`(`details.limit = "result_depth"` 或 `"result_count"`) |
| 权限 | 展开后按提问人**此刻**的决策授权与改写:编号产生之后被收回的数据集,引用时同样报不存在;新增的行过滤、脱敏立即生效 | 同 S4 |
| 保留前缀 | 用户自己写 `__df_result_…` 或任何 `__df_` 开头的名字 | 400 `reserved_name`(§16) |
| 审计 | 访问审计记 `result_refs`(编号与展开后的来源数据集) | — |

**输出**:每个表引用 → CTE 或数据集逻辑名;去重后的数据集清单。

## 19. S4 授权检查

对去重后的每个数据集按 §10 判定,动作 = 用途为导出时 `export`,否则 `query`。按数据集在原文中首次出现的顺序判,遇到第一个不过即返回(结果确定)。

| 情形 | 回应 |
|---|---|
| 未登记;或没有任何可发现的授权;或合并后一列都不暴露 | 404 `dataset_not_found`,三者**措辞完全一致**(H5;V1 同口径;状态码与《06》同码一致) |
| `api` 数据集有必填参数(§22.3) | 422 `api_dataset_not_queryable`(《06》同码) |
| 可发现(持 `discover`)但没有 `query` | 403 `dataset_query_forbidden` |
| 有 `query` 没有 `export`,用途为导出 | 403 `dataset_export_forbidden` |
| 允许 | 记下决策,进入 S5 |

`dataset_query_forbidden` 是 H5 唯一的例外:持 `discover` 的人在目录里本来就看得到这个数据集,回「不存在」不保护任何信息,只会误导;V1 网关的策略输入没有「可发现」这一档,所以统一报不存在。

**输出**:数据集 → 决策(行条件、逐列规则)。

## 20. S5 列校验(qualify、第二遍白名单、必带过滤列)

在**将要执行的那棵树**上做(V1 `_qualify_columns`),本步改写后的树直接进入 S6。

| 步 | 动作 | 失败 |
|---|---|---|
| 1 | 按每个数据集的决策构造「暴露列」schema:可见列取登记类型,脱敏列一律记为 `VARCHAR`(下游只见脱敏文本),隐藏列不放 | — |
| 2 | `qualify(root, dialect="duckdb", schema=暴露列, validate_qualify_columns=True, identify=True)`:补全表限定、展开 `*`、标识符加引号 | 见第 3 步 |
| 3 | `OptimizeError` 的文本匹配三个正则之一即为列不存在(V1 坑 4):`Column '(.+?)' could not be resolved`、`Unknown column: (\S+)`、`Cannot automatically join: (\S+)`;其余 `OptimizeError` 按语法不支持拒绝(失败时宁可拒绝) | 400 `column_not_found` / 400 `syntax_not_allowed` |
| 4 | **第二遍白名单**(H3):qualify 会引入新节点,如表别名当整行时生成 `TableColumn` | 400 `syntax_not_allowed` |
| 5 | **未限定列补查**(V1 坑 1):qualify 对 `HAVING max(不存在的列)` 不报错、原样留成未限定列。qualify 之后,合法的未限定列只剩「引用本层 SELECT 的输出别名」一种,其余一律按列不存在 | 400 `column_not_found` |
| 6 | **必带过滤列**(§20.1) | 400 `required_filter_missing` |
| 7 | 产出审计用的「数据集.列」引用清单;qualify 后投影是显式的,按列级血缘给每个输出列打脱敏标记(引用到任一脱敏列即为脱敏) | — |

- V1 实测:隐藏列出现在 SELECT、WHERE、ORDER BY、GROUP BY、HAVING、JOIN ON、USING、相关子查询、窗口、派生表、CTE、引号大写写法里,一律 `column_not_found`,措辞与真不存在的列完全一致(H5)。
- 两个表都有同名列又不写表名时,qualify 报的也是 `could not be resolved`,于是归为 `column_not_found`,与 DuckDB 原生的「列名二义」提示不同(V1 坑 5)。接受:用户写上表名即可。
- **本步对行列权限不承担安全职责**:隐藏列在安全派生表里根本不存在,即使这里漏判,引擎绑定时同样报「列不存在」。本步的安全价值在第 4 步(挡住 qualify 新引入的节点),其余价值是错误码统一、审计准确与保护客户库(第 6 步)。
- 输出列名:qualify 给没有别名的表达式起名 `_col_0`、`_col_1`(V1 坑 10),与直接在 DuckDB 里执行原文的列名(如 `count_star()`)不同。正式实现在展示层把 `_col_N` 还原为原文表达式文本;未还原前记为已知局限 L8。

### 20.1 必带过滤列 `required_filters`

《06》§4.1 对行数估计 > 500 万的直连表建议设「必带过滤列」,由网关对不含这些列谓词的查询直接拒绝。规则:

| 项 | 规定 |
|---|---|
| 定义 | 数据集元数据 `required_filters`:1–5 个列名(必须是对该主体暴露的列之外也可以——列可隐藏,谓词仍在派生表外层写不出来,所以建议只选可见列;保存时若对某授权全部隐藏,`df.dataset.manage` 页面给出提示) |
| 满足条件 | 对每个引用该数据集的地方,在**同一层 SELECT** 的 `WHERE`(或该引用作为内连接一侧时的 `ON`)里,存在一个**顶层 AND 合取项**,形如 `<该引用.必带列> <运算符> <字面量或字面量列表>`(运算符为 `=`、`IN`、`BETWEEN`、`>`、`>=`、`<`、`<=` 之一);任一必带列满足即可【假设:多个必带列取「其一」,如「按日期或按门店过滤至少一个」;要求全部的场景再加配置】 |
| 不算数的写法 | `OR` 分支里的条件、`IS NOT NULL`、与另一列比较、函数包裹列(`date_trunc('day', d) = …`) |
| 违反 | 400 `required_filter_missing`,`details = {"dataset","columns"}`,`message`「查询<数据集>时须按以下任一列过滤:…」 |
| 作用渠道 | 全部渠道;指标、面板等由系统编译的 SQL 同样检查(编译器负责带上过滤) |

理由:直连表的查询会整句下推到客户生产库(V3),不带选择性条件的全表扫描压力落在客户库上;这一步把保护前移到解析期。

## 21. S6 改写

### 21.1 安全派生表

每个数据集引用替换为(V1 `_safe_select`):

```sql
(SELECT <逐列:可见列 "__src"."物理列" AS "逻辑列";脱敏列 <脱敏表达式> AS "逻辑列";隐藏列不出现>
 FROM "库"."模式"."表" AS "__src"
 [WHERE <合并后的行条件>])
AS "<别名>"
```

- 列序 = 数据集登记的列序;`SELECT *` 已在 S5 被 qualify 按暴露列展开,只会得到可见列与脱敏列(V1 实测)。
- 行条件为 TRUE 时不写 `WHERE`;为 FALSE 时写 `WHERE FALSE`。
- 物理表写全「库.模式.表」(H6);库名是引擎里的挂载别名:直连源为 `src_<源键>`(《06》§4.2),湖仓为本租户 DuckLake 挂载名(《08》§4.2)。下文示例里的 `src_crm01`、`lake_t1` 只是示意。

### 21.2 算法

```python
def rewrite_tables(root, datasets):                    # 对应 V1 _rewrite_tables
    refs = resolve_tables(root)                         # qualify 重建了部分节点,在新树上重新解析(§18.2)
    cte_names = {id(cte): f"__cte_{i}" for i, cte in enumerate(root.find_all(exp.CTE))}
    for table, cte in refs:
        if cte is not None:                             # H2:引用 CTE 的地方改成生成名
            table.set("this", exp.to_identifier(cte_names[id(cte)]))
            continue
        ds = datasets[f"{table.db.lower()}.{table.name.lower()}"]
        alias = table.args.get("alias") or exp.TableAlias(this=exp.to_identifier(table.name))
        table.replace(exp.Subquery(this=safe_select(ds), alias=alias.copy()))
    for cte in root.find_all(exp.CTE):                  # H2:CTE 定义处同样改名
        cte.args["alias"].set("this", exp.to_identifier(cte_names[id(cte)]))

def safe_select(ds):                                    # 对应 V1 _safe_select
    projections = []
    for col in ds.columns:                              # 登记顺序
        rule = ds.decision.cols[col.id]
        if rule == HIDDEN:
            continue
        ref = exp.column(col.physical_name, table="__src")
        value = ref if rule == VISIBLE else mask_expr(col, ref)          # §9.3
        projections.append(exp.alias_(value, col.name))
    select = exp.select(*projections).from_(
        exp.alias_(exp.to_table(ds.physical_three_part), "__src", table=True))   # H6
    rows = compile_rows(ds.decision.rows)               # §6.6 字面量;§7.2 可见集合
    return select if rows is TRUE else select.where(rows)

def apply_limit(root, max_rows):                        # 对应 V1 _apply_limit
    cap = max_rows + 1
    limit = root.args.get("limit")
    if limit is None:
        root.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
    elif int(limit.expression.this) > cap:              # S2 已保证是整数字面量
        limit.set("expression", exp.Literal.number(cap))
```

**行数上限为什么改顶层 `LIMIT` 而不外包一层**:外包 `SELECT * FROM (原查询) LIMIT n` 会让内层 `ORDER BY` 的顺序失去保证。改顶层 `LIMIT` 语义精确(V1 实测 5 条):没写 `LIMIT` 时补「上限 + 1」;用户 `LIMIT` ≤ 上限时保留(永不截断);大于时压到「上限 + 1」;取回行数 > 上限即判截断、丢弃多出的一行并标 `truncated = true`;恰好等于上限不算截断;集合运算的顶层 `LIMIT` 作用于整个集合;`OFFSET` 原样保留。

### 21.3 改写示例

以下改写结果由 V1 `gateway.py` 生成(只把脱敏函数换成本文 §9.3 的版本,示例 2 起简写为 `⟨mask_phone(…)⟩` 等),夹具见附录 A.1(成员 U:部门 `D_EAST`,下级 `D_EAST_SH`、`D_EAST_HZ`;属性 `region = ["华东"]`)。结果由同构 SQL 在 DuckDB 2.0.1 上真跑核对。sqlglot 生成时把 `VARCHAR` 写作 `TEXT`,两者在 DuckDB 中等价。

**示例 1:单表,脱敏列出现在 WHERE**

```sql
-- 用户
SELECT name, phone FROM crm.customers WHERE phone LIKE '138%' ORDER BY name
```

```sql
-- 改写后
SELECT
  "customers"."name" AS "name",
  "customers"."phone" AS "phone"
FROM (
  SELECT
    "__src"."id" AS "id",
    "__src"."name" AS "name",
    CASE
      WHEN CAST("__src"."phone" AS TEXT) IS NULL
      THEN NULL
      WHEN LENGTH(CAST("__src"."phone" AS TEXT)) >= 8
      THEN LEFT(CAST("__src"."phone" AS TEXT), 3) || REPEAT('*', LENGTH(CAST("__src"."phone" AS TEXT)) - 7) || RIGHT(CAST("__src"."phone" AS TEXT), 4)
      WHEN LENGTH(CAST("__src"."phone" AS TEXT)) <= 2
      THEN REPEAT('*', LENGTH(CAST("__src"."phone" AS TEXT)))
      ELSE LEFT(CAST("__src"."phone" AS TEXT), 1) || REPEAT('*', LENGTH(CAST("__src"."phone" AS TEXT)) - 2) || RIGHT(CAST("__src"."phone" AS TEXT), 1)
    END AS "phone",
    "__src"."region" AS "region",
    "__src"."owner_id" AS "owner_id"
  FROM "src_crm01"."public"."customers" AS "__src"
  WHERE
    "__src"."region" IN ('华东')
) AS "customers"
WHERE
  "customers"."phone" LIKE '138%'
ORDER BY
  "name"
LIMIT 10001
-- 结果:[('张三', '138****1234')];id_card(secret)、credit_limit(显式隐藏)不在派生表里
```

**示例 2:多表关联 + `SELECT *`**

```sql
-- 用户
SELECT * FROM crm.customers AS c JOIN crm.orders AS o ON o.customer_id = c.id
```

```sql
-- 改写后(qualify 已把 * 展开成两个派生表暴露的 11 列)
SELECT
  "c"."id" AS "id", "c"."name" AS "name", "c"."phone" AS "phone", "c"."region" AS "region", "c"."owner_id" AS "owner_id",
  "o"."id" AS "id", "o"."customer_id" AS "customer_id", "o"."amount" AS "amount", "o"."dept_id" AS "dept_id",
  "o"."created_at" AS "created_at", "o"."status" AS "status"
FROM (
  SELECT "__src"."id" AS "id", "__src"."name" AS "name", ⟨mask_phone("__src"."phone")⟩ AS "phone",
         "__src"."region" AS "region", "__src"."owner_id" AS "owner_id"
  FROM "src_crm01"."public"."customers" AS "__src"
  WHERE "__src"."region" IN ('华东')
) AS "c"
JOIN (
  SELECT "__src"."id" AS "id", "__src"."customer_id" AS "customer_id",
         ⟨mask_money_band("__src"."amount")⟩ AS "amount", "__src"."dept_id" AS "dept_id",
         "__src"."created_at" AS "created_at", "__src"."status" AS "status"
  FROM "src_crm01"."public"."orders" AS "__src"
  WHERE "__src"."dept_id" IN ('D_EAST', 'D_EAST_SH', 'D_EAST_HZ')
) AS "o"
  ON "o"."customer_id" = "c"."id"
LIMIT 10001
-- 结果 2 行:
--   ('C1','张三','138****1234','华东','U1','O1','C1','1万–10万','D_EAST',2026-11-02 10:00,'paid')
--   ('C3','李','**','华东',NULL,'O3','C3','<0','D_EAST_SH',2026-11-04 10:00,'open')
```

**示例 3:CTE 与数据集同名 + UNION ALL**

```sql
-- 用户
WITH customers AS (SELECT customer_id, count(*) AS n FROM crm.orders GROUP BY customer_id)
SELECT c.name, x.n FROM crm.customers AS c JOIN customers AS x ON x.customer_id = c.id
UNION ALL
SELECT name, 0 FROM crm.customers WHERE region = '华北'
```

名称解析:`crm.orders` → 数据集;一段名 `customers` → CTE;两处两段名 `crm.customers` → 数据集。CTE 改名为 `__cte_0`(H2),所以第二个分支里派生表的别名 `customers` 与 CTE 不会混淆。

```sql
-- 改写后
WITH "__cte_0" AS (
  SELECT "orders"."customer_id" AS "customer_id", COUNT(*) AS "n"
  FROM (
    SELECT "__src"."id" AS "id", "__src"."customer_id" AS "customer_id",
           ⟨mask_money_band("__src"."amount")⟩ AS "amount", "__src"."dept_id" AS "dept_id",
           "__src"."created_at" AS "created_at", "__src"."status" AS "status"
    FROM "src_crm01"."public"."orders" AS "__src"
    WHERE "__src"."dept_id" IN ('D_EAST', 'D_EAST_SH', 'D_EAST_HZ')
  ) AS "orders"
  GROUP BY "orders"."customer_id"
)
SELECT "c"."name" AS "name", "x"."n" AS "n"
FROM (
  SELECT "__src"."id" AS "id", "__src"."name" AS "name", ⟨mask_phone("__src"."phone")⟩ AS "phone",
         "__src"."region" AS "region", "__src"."owner_id" AS "owner_id"
  FROM "src_crm01"."public"."customers" AS "__src"
  WHERE "__src"."region" IN ('华东')
) AS "c"
JOIN "__cte_0" AS "x"
  ON "x"."customer_id" = "c"."id"
UNION ALL
SELECT "customers"."name" AS "name", 0 AS "0"
FROM (
  SELECT "__src"."id" AS "id", "__src"."name" AS "name", ⟨mask_phone("__src"."phone")⟩ AS "phone",
         "__src"."region" AS "region", "__src"."owner_id" AS "owner_id"
  FROM "src_crm01"."public"."customers" AS "__src"
  WHERE "__src"."region" IN ('华东')
) AS "customers"
WHERE "customers"."region" = '华北'
LIMIT 10001
-- 结果:[('张三', 1), ('李', 1)];第二个分支 0 行——用户的 region = '华北' 在派生表外层,
--       派生表里只有华东的行。LIMIT 作用于整个 UNION ALL。
```

**示例 4:随本体可见 + GROUP BY**(V1 未实现随本体可见,本例按 §7.2 手写,形态与网关输出一致)

```sql
-- 用户
SELECT status, count(*) FROM zens.work_order GROUP BY status
```

```sql
-- 改写后(U 在主程序里可见的工单编号 = {R1, R2},已注册为本次查询专用临时关系 "__vis_1")
SELECT "work_order"."status" AS "status", COUNT(*) AS "_col_1"
FROM (
  SELECT "__src"."record_id" AS "record_id", "__src"."title" AS "title",
         "__src"."status" AS "status", "__src"."dept_id" AS "dept_id"
  FROM "lake_t1"."zens"."work_order" AS "__src"
  WHERE CAST("__src"."record_id" AS VARCHAR) IN (SELECT "k1" FROM "__vis_1")
) AS "work_order"
GROUP BY "work_order"."status"
LIMIT 10001
-- 结果两组:('done', 1)、('open', 1);R3 不在可见集合里
```

**示例 5:用户 LIMIT 超上限**

```sql
-- 用户
SELECT id FROM crm.customers ORDER BY id LIMIT 50000
```

```sql
-- 改写后
SELECT "customers"."id" AS "id"
FROM (
  SELECT "__src"."id" AS "id", "__src"."name" AS "name", ⟨mask_phone("__src"."phone")⟩ AS "phone",
         "__src"."region" AS "region", "__src"."owner_id" AS "owner_id"
  FROM "src_crm01"."public"."customers" AS "__src"
  WHERE "__src"."region" IN ('华东')
) AS "customers"
ORDER BY "id"
LIMIT 10001
-- 结果 3 行,truncated = false
```

### 21.4 体积

改写会放大 SQL 文本(V1:`SELECT * FROM sales.orders` 26 字符改写后 709 字符;两表关联 101 字符改写后 850 字符),主要是派生表的投影列与脱敏表达式。审计只存改写后 SQL 的哈希(§26)。

## 22. S7 物理映射与路由

### 22.1 物理映射

数据集登记里存:路由类型、物理关系(挂载别名、模式、表名,三段写全)、逐列物理名与引擎类型。物理名只在网关内部与运维日志里出现,从不出现在返回、错误信息、访问审计的明文字段里(H10、§26)。

### 22.2 路由

| 路由 | 适用 | 物理引用 | 下推 | 限制 |
|---|---|---|---|---|
| `lake` | 湖表(`lake` 分类) | 本租户 DuckLake 目录挂载后的三段名。目录放在 `df-postgres` 的本租户专属模式、由本租户专属库账号拥有,凭证经 `CREATE SECRET` 传入,挂载后锁定(V4 四件套,《08》§4.2)。**`df-server` 的查询实例:DuckLake 以 `READ_ONLY` 挂载,且湖仓数据卷在操作系统层只读**(02 §3.1;V2 #8:两者叠加后查询照常、`COPY TO` 与 `INSERT` 都失败)。湖仓只由 `df-worker` 写 | 引擎内 | 期二起 |
| `attach` | PostgreSQL、MySQL 直连表 | 扩展只读挂载(`READ_ONLY`,凭证走 `CREATE SECRET`,《06》§4.2)后的三段名 `src_<源键>.<模式>.<表>` | **单源查询整句下推**(V3:过滤、聚合、`LIMIT` 整句交给源库执行,有源端日志为证);安全派生表(行条件与脱敏表达式)随整句一起在源端执行 | V3:`READ_ONLY` 挂载用有写权限的管理员账号也写不进去;源端仍建议只读账号并设语句超时(《06》§4.2 机密里的 `statement_timeout`) |
| `pull` | SQL Server 直连表(pymssql)与 `api` 数据集(§22.3),《06》§2.5、§4.7 | 本次查询专用临时关系 `__pull_<n>` | 网关给出「派生表需要的列(可见 + 脱敏原列 + 行条件用到的列)」与可下推的简单条件(形态以《06》§4.7 为准),连接器取数;下推只用来少取行,**不是安全边界**:安全派生表的行条件与脱敏在引擎里对 `__pull_<n>` 完整再执行一遍 | 行数与字节上限按《06》§4.7(页面、控制台、数据接口 200,000 行 / 64 MiB,智能体 50,000 行 / 16 MiB),超出 422 `pull_limit_exceeded`;每句 ≤ 2 个拉取【假设】 |

- 为什么湖仓必须操作系统只读:湖仓数据目录必须放进 `allowed_directories`,DuckLake 才能读 Parquet;于是同一会话里的 SQL 也能对这个目录 `read_parquet`、`glob` 读原始文件(不经行列权限),甚至 `COPY TO` 写文件(V2 #4、#7)。网关拒绝一切表函数与非查询语句是第一道,操作系统只读是第二道。
- 整句下推的后果:①行条件与脱敏表达式按**源端的函数语义**求值(PostgreSQL、MySQL 的 `left`、`right`、`length`、`repeat`、`||`、`CASE` 与 DuckDB 一致的部分才可用)——记为已知局限 L13【待实测:§9.3 每个脱敏表达式经各源整句下推后的输出与 DuckDB 逐字一致】;②查询压力落在客户生产库,所以需要 §20.1 必带过滤列与源端语句超时。
- 拉取路由的安全派生表建在 `__pull_<n>` 之上;临时关系查询结束即删。用户 SQL 引用不到它(一段名永不当数据集,§18.2)。SQL Server 下推条件里的字符串比较按源端排序规则执行(缺省大小写不敏感),与引擎内的再执行结果可能不同;由于引擎内对行条件完整再执行一遍,差异只会让结果变少、不会变多(《06》§2.5 局限 4)。

### 22.3 接口读端点能否进 SQL:**能,但有条件**

`api` 分类的数据集满足以下全部条件才可出现在 SQL 里:①登记时声明「可进 SQL」;②没有必填参数(或全部参数有默认值);③单次拉取在 §22.2 上限内。其余接口读端点不进 SQL,只经智能体工具或数据服务接口按参数调用(《06》《11》)。有必填参数的接口数据集写进 SQL → 422 `api_dataset_not_queryable`(《06》§4.7、§5.4 同口径);超出拉取上限 → 422 `pull_limit_exceeded`(《06》同码)。

### 22.4 跨源关联

| 规则 | 违反时 |
|---|---|
| 一句 SQL 里不同数据源 ≤ 4 个(湖仓算 1 个)【假设】 | 400 `too_complex`(`details.limit = "sources"`) |
| 跨源关联时,每个直连数据集按登记的行数估计(《06》发现结果)≤ 1,000,000 行(V3 建议的单侧上限)【假设:以登记时的估计判断,估计过期的偏差由实例内存上限兜底】 | 422 `cross_source_too_large`,`message` 建议先同步入湖(期二) |

- 依据(V3):跨源关联只在各自源下推本源的过滤,另一侧**整表拉取**所需列;PostgreSQL 侧拉 100 万行 × 3 列、全量关联约 0.5 秒,进程峰值约 200 MB。
- 跨源关联在本租户实例里执行;各源的行列规则在各自派生表里已生效。
- 不存在跨租户关联:名称只在本租户登记里解析,引擎实例只挂载本租户的目录与源。

### 22.5 引擎实例与租户

- **一个租户一个执行实例,缓存复用**(V3;《08》§2.4):新建实例(加载三个扩展、设上限、锁定)约 70 ms,再挂一个 PostgreSQL 源约 110 ms、挂 DuckLake 约 140 ms;复用已挂好的实例每次只要 0.1–1.3 ms,每多常驻一个租户实例约 4–6 MB。**不得每查询新建,也不以「一实例一查询」作为默认。**
- `memory_limit`、`threads` 是实例级上限,同一实例的并发查询共用(V2、V3);租户之间共用实例就会互相挤占,所以绝不共用。
- 实例只挂载该租户的湖仓目录与数据源;要给别的租户用,只能销毁重建。
- 每条查询在实例上开一个**专用游标**执行,用完即关(超时中断必须对这个游标调用,§25.2)。
- 实例的建立顺序、锁定、自检、换代、淘汰与空闲回收全部以《08》§2.2–2.5 为准。

## 23. S8 生成与输出自检

| 步 | 动作 | 失败 |
|---|---|---|
| 1 | `sql = root.sql(dialect="duckdb", identify=True, comments=False)`(H1) | — |
| 2 | 重新解析 `sql`,逐个检查表引用(H4,V1 `_verify_output`):①名字(三段,小写)属于本次计划的物理表,且别名恰为 `__src`;②名字以 `__cte_` 开头且不带库名;③本次查询注册的 `__vis_<n>`、`__pull_<n>`;④`this` 为 `GenerateSeries` 且参数全为常量的时间轴(§17.2)。其余表函数在这里同样过不了 | 500 `internal_error` |

自检失败说明改写器有缺陷:**不执行**,写一条安全告警日志(含请求编号与语法树摘要,不含行过滤取值)。V1 实测输出自检约占改写耗时的三分之一(重新解析),是有意保留的代价:它防的是「生成器与解析器理解不一致」与改写器自身的漏洞。

## 24. 限额

| 渠道或用途 | 超时 | 返回行上限 | 结果字节上限 |
|---|---|---|---|
| `web` | 30 秒 | 10,000 | 32 MiB |
| `sql` | 30 秒 | 10,000 | 32 MiB |
| `dashboard` | 30 秒 | 10,000 | 32 MiB |
| `agent` | 10 秒 | 200 | 256 KiB |
| `open_api` | 15 秒 | 每页 10,000 | 32 MiB |
| 用途 `export`(`web`/`sql`) | 300 秒 | 1,000,000 | 文件 1 GiB |

- 超时与行数取自 02 §10;结果字节、导出各值为【假设】(理由:32 MiB 约为万行宽表的 JSON 体量上沿;智能体 256 KiB 在工具层再截到 32 KB 文本前留足余量)。V3:换到更慢的 CPU 上超时初值仍有余量(本机最重单查询 0.7 秒,10 并发千万行聚合 p95 1.5 秒)。
- **内存与线程是租户级、不是单查询级**:每个租户执行实例 `memory_limit = '512MiB'`、`threads = 2`(02 §10),实例内并发查询共用;**没有「单查询内存上限」**(V3)。必须写 `MiB`:`'512MB'` 按十进制只有约 488 MiB(V2)。实测:
  - V3(Linux 容器、2 线程 / 512 MB):千万行常见聚合单查询 p95 0.01–0.24 秒;10 个千万行聚合同时打到同一实例 p95 1.16 秒,峰值常驻内存 435 MB;
  - V2:不配落盘目录时,超限查询 0.24 秒内报内存不足,进程与连接都存活 → 422 `query_resource_exceeded`;`df-server` 查询实例不落盘(《08》§2.5);
  - V3:`memory_limit` 只约束 DuckDB 的缓冲区,进程常驻内存会超过它(单查询最重时 592 MB),容器内存按「活跃租户实例数 × `memory_limit` × 1.3 + 约 130 MB 底座」留余量(《14》)。
  - V3 的绝对耗时在 Apple M4 上测得,目标 4 核 8G x86 机型上的倍数【待确认:V3 遗留项】。
- **并发**:每个租户实例内同时执行的查询 ≤ 4(V3 建议初值;导出另计 ≤ 1);每成员 ≤ 2【假设】;排队最多等 5 秒,等不到 429 `engine_busy`(`Retry-After: 2`,与《08》§2.3 同一个码)。《08》§2.3 的租户实例并发缺省 `DF_ENGINE_TENANT_CONCURRENCY = 4`,与本条及 V3 一致。
- 只读:由 S1 语句根白名单 + 挂载只读(§22.2)+ 引擎锁定共同保证。
- 行数:§21.2;字节:取数时累计已编码字节,超出即停止取数并标 `truncated = true`、`truncated_by = "bytes"`。
- 租户可在平台上限内调低这些值(`df.settings.manage`),不能调高;平台上限即上表的值,写成代码常量,不设环境变量(以《14》§3.4 为准)。

## 25. 执行、取消与错误归一

### 25.1 执行

| 步 | 动作 | 失败 |
|---|---|---|
| 1 | 取本租户的缓存实例(§22.5;不存在则按《08》§2.2 建立),开一个专用游标 | 排队超时 429 `engine_busy`;实例建立失败 503 `engine_unavailable` |
| 2 | 注册本次临时关系(`__vis_<n>`、`__pull_<n>`) | 503 `engine_unavailable` |
| 3 | 在专用游标上执行 S8 的 SQL,同时启动计时器(§25.2);按批取回,边取边累计行数与字节,到上限即停止并中断剩余计算 | 见 25.3 |
| 4 | 删除临时关系,关闭游标,取消计时器;中断后线程不归还或出现内部错误的实例标记为「坏」,按《08》§2.4 排空后重建 | — |

### 25.2 超时与取消

- DuckDB 2.0.1 **没有语句超时设置**(V2 #26)。做法(V2 `run_with_timeout`):每条查询一个专用游标;另起计时器,到点对**这个游标**调用 `interrupt()`;游标抛 `InterruptException` 且计时器已触发 → 504 `query_timeout`。
- **必须对执行查询的游标调用中断**:V2 实测对父连接调用中断不了游标上的查询(1.5 秒后仍在跑)。计时器只绑这个游标、用完即关,迟到的中断不会误伤下一条查询;查询刚结束、游标已关闭时的中断属预期竞态,忽略。
- V2 实测:0.5 秒超时 5 次中位 0.505 秒返回;中断时延中位 0.2 ms;中断后连接可继续用。高负载下的时延【待确认:V2 遗留项】。
- 直连源另设源端语句超时(PostgreSQL 在机密的 `OPTIONS` 里设 `statement_timeout`,《06》§4.2),防止引擎侧中断后源端仍在跑;MySQL 与 SQL Server 的对应手段以《06》为准。
- 取消:用户在页面点「取消」(`POST /api/v1/queries/{query_id}/cancel`,只能取消自己的查询,与《12》§3.5 一致)或客户端断开 → 同样对该游标中断;仍在等待的请求收到 409 `query_canceled`。
- 两者都写访问审计,`status` 分别为 `timeout`、`cancelled`。

### 25.3 错误归一

引擎异常一律转成网关错误码;`message` 用固定模板,**不透传引擎原文**。H10:任何对外的错误信息(含 `details`)在返回前过一道脱敏,去掉连接串(`postgres:…`、`host=…`、`user:pass@`、`dbname=…` 形态)、本机路径(以 `/` 或盘符开头的路径)、挂载别名、`__src`、`__cte_`、内网地址;V4 实测这两类(连接串连同口令、数据目录完整路径)都会出现在引擎原文里。凭证本来就只经 `CREATE SECRET` 传入(《06》§4.2),脱敏是第二道。

| 引擎异常(DuckDB Python 异常类) | 网关错误码 | 说明 |
|---|---|---|
| `BinderException` | 400 `query_invalid` | 类型不匹配、聚合与分组不合等。`details.hint` 只在引擎首行信息匹配「可安全转述」的白名单模式(如 `No function matches the given name and argument types '<函数>(<类型>)'`)且通过上面的脱敏时给出;否则不给 |
| `ConversionException`、`OutOfRangeException`、`InvalidInputException`(运行期) | 422 `query_runtime_error` | 不带任何引擎信息(§17.7) |
| `InterruptException` | 504 `query_timeout` / 409 `query_canceled` | 按中断原因 |
| `OutOfMemoryException` | 422 `query_resource_exceeded` | 提示缩小范围或加聚合 |
| `IOException`、`HTTPException`(读源、读湖);数据源在本代实例里挂载失败或熔断打开 | 502 `source_unreachable` | 与《06》同码;`details.category` 取《06》§3.3 的归类,`details.space` 为空间 key(用户已知) |
| `PermissionException` | 500 `internal_error` + 安全告警 | 说明有文件或扩展访问越过了网关、撞上了引擎锁定,必须排查 |
| `CatalogException`、`ParserException` | 500 `internal_error` + 告警 | S3、S8 之后不应再出现 |
| 其他 | 500 `internal_error` | 原因只写日志(日志同样不写口令,《15》§6) |

## 26. 访问审计 `access_log`

### 26.1 字段

| 字段 | 说明 |
|---|---|
| `id`、`tenant_id` | — |
| `occurred_at`、`duration_ms` | 开始时刻、耗时 |
| `request_id` | 入口生成的请求编号(即响应头 `X-Request-ID`);智能体渠道另记 `_meta` 的 `zens/request_id` 供两边对账 |
| `query_id` | 网关查询编号(取消用) |
| `channel`、`origin`、`purpose` | §15 |
| `principal_kind`、`principal_id`、`principal_name` | 成员为用户 id 与姓名快照;应用为应用 id 与名称 |
| `agent_turn_id`、`agent_tool`、`agent_key`、`agent_version`、`agent_trial` | 智能体渠道:回合编号与工具名取令牌 `trn`、`tcl`,其余取 `_meta`(§2.3) |
| `tool_arguments` | 智能体渠道的工具参数(超 4 KB 截断,《11》§3.5) |
| `dashboard_id`、`widget_id`、`data_api_id`、`export_id` | 对应来源时填写 |
| `sql_text` | 原始 SQL 全文(≤ 100,000 字符) |
| `sql_hash` | 原始 SQL 的 SHA-256 |
| `rewritten_hash` | 改写后 SQL 的 SHA-256(改写后全文含物理名与行过滤取值,不落审计;需要时用权限体检重放) |
| `datasets` | `[{"id","name"}]` |
| `columns` | `[{"dataset","column","rule"}]`,S5 的引用清单 |
| `grants` | 参与的授权 id |
| `row_filters` | `[{"dataset","text"}]`,未代入变量值的人话条件 |
| `inherit` | `[{"dataset","object","mode":"unrestricted"\|"set","size"}]` |
| `result_refs` | 智能体渠道引用的 `result.<编号>` 与展开后的来源数据集(§18.4) |
| `metrics`、`cache_hit` | 指标查询用到的指标 key、是否命中结果缓存(《09》§4.9) |
| `rows_returned`、`bytes_returned`、`truncated`、`truncated_by` | — |
| `status` | `ok` / `denied` / `rejected`(语法或白名单)/ `error` / `timeout` / `cancelled` |
| `error_code` | 失败时的网关错误码 |
| `authz_version`、`policy_version` | 判定所用版本 |
| `client_ip` | 页面与开放接口的来源 IP(智能体渠道为主程序服务地址) |

### 26.2 规则

- **只增不改**:应用数据库角色对该表只有 `INSERT`、`SELECT`;按月分区,超过保留期由维护任务以「删分区」方式清理(该任务用单独的维护角色)。防篡改的锚定做法见《15》§3 T-21。
- 保留期:`DF_ACCESS_LOG_RETENTION_DAYS`,缺省 180 天,范围 30–1095【假设】。
- 写入时机:每个请求在返回前写一条(含被拒、失败的)。**写不进 → 不返回结果**:503 `audit_unavailable`,结果丢弃。理由:访问审计是数据权限的问责基础,可以不给数据,不能给了数据却没有记录。
- 不记:结果行的任何内容、行过滤变量的代入值(属性值)、改写后 SQL 全文、凭证。
- 查看:`df.audit.view`;审计本身的导出写操作审计。审计里的 `sql_text` 可能含用户手写的字面量(如手机号),是审计查看者可见的敏感内容,见《15》§6。

## 27. 返回形状

```json
{"query_id": "0f3c…",
 "columns": [{"name": "name", "type": "VARCHAR", "masked": false},
             {"name": "phone", "type": "VARCHAR", "masked": true}],
 "rows": [["张三", "138****1234"]],
 "row_count": 1,
 "truncated": false,
 "truncated_by": null,
 "elapsed_ms": 42,
 "applied": {
   "filtered": true,
   "summary": "已按你的权限过滤:「客户清单」只含你可见范围内的行;手机号已脱敏",
   "datasets": [{"name": "crm.customers", "row_filtered": true, "masked_columns": ["phone"]}]}}
```

| 键 | 规则 |
|---|---|
| `columns[].name` | 输出列名;qualify 生成的 `_col_N` 在展示层还原为原文表达式文本(§20 末条) |
| `columns[].type` | 引擎类型名(`VARCHAR`、`BIGINT`、`DECIMAL(18,2)`、`DOUBLE`、`BOOLEAN`、`DATE`、`TIMESTAMP`、`TIMESTAMP WITH TIME ZONE` 等);脱敏列恒为 `VARCHAR` |
| `columns[].masked` | §20 第 7 步 |
| `rows` | 二维数组,按列位置;编码:`DECIMAL` 与超出 ±2^53 的整数为字符串(防精度丢失);日期 `YYYY-MM-DD`;时间戳 RFC 3339;NaN 与正负无穷为字符串 `"NaN"`、`"Infinity"`、`"-Infinity"`;其余复杂类型不会出现(白名单不产出) |
| `truncated` / `truncated_by` | `rows` / `bytes` / null |
| `applied.filtered` | 任一数据集有行条件、脱敏列或随本体可见时为 true |
| `applied.summary` | 给人看的一句话;**不提隐藏列**(隐藏列等同不存在,连「有几列被隐藏」也不说) |
| `applied.datasets[]` | 每个数据集是否有行条件、哪些列被脱敏;不给行条件内容(看自己的条件走权限体检或「我的权限」页) |

请求编号在响应头 `X-Request-ID`,不在响应体里(02 §12)。智能体渠道经 MCP 返回时,外层包装与「业务失败用成功响应 + `isError`」的规则归《03》§13.2 与《11》;`code` 与本表一致。

## 28. 错误码表

同一个 `code` 只对应一个 HTTP 状态;错误形状 `{"error":{"code","message","details"}}`(02 §12)。通用码(`bad_request`、`validation_failed`、`not_found`、`internal_error`)含义同主程序契约§1.9。网关解析与改写阶段的 11 个类别取自 V1 `GatewayError`(V1 未定 HTTP 状态,下表补齐);其余为执行、权限管理与审计阶段的码。

| HTTP | code | 含义 | 何时出现 | 来源 |
|---|---|---|---|---|
| 400 | `input_too_large` | SQL 过长 | S0 | V1 |
| 400 | `syntax_error` | 分词或解析失败、含空字符、空语句、`EXPORT`/`IMPORT DATABASE` 等解析不了的语句 | S0、S1 | V1 |
| 400 | `multiple_statements` | 多于一条语句 | S1 | V1 |
| 400 | `statement_not_allowed` | 不是只读查询 | S1 | V1 |
| 400 | `syntax_not_allowed` | 节点或附加部分不在白名单;作用域无法确定;非列错误的 qualify 失败 | S2、S3、S5 | V1 |
| 400 | `function_not_allowed` | 函数(含表函数、透传函数)不在白名单 | S2 | V1 |
| 400 | `too_complex` | 括号超 32 层、语法树超 128 层、sqlglot 递归超限、数据源数超上限 | S1、S2、S7 | V1 + §22.4 |
| 404 | `dataset_not_found` | 未登记、无权、写法不是「空间.名」、`result.<编号>` 找不到(措辞统一) | S1、S3、S4 | V1(状态随《06》同码) |
| 400 | `column_not_found` | 隐藏列与真不存在的列(措辞统一) | S5 | V1 |
| 422 | `policy_error` | 策略本身损坏(行过滤引用的列已不在登记里却未标失效、未知运算符、未知脱敏函数、`identity` 匹配时对象的识别方式被删或暂停);失败时宁可拒绝 | S4、S6、S7 | V1(变量缺失的处理见 §6.5 第 4 条) |
| 500 | `internal_error` | 输出自检失败、引擎越权撞墙、未知错误 | S8、§25.3 | V1 |
| 400 | `reserved_name` | 用户写了 `__df_` 开头的名字 | S1 | 07 |
| 400 | `required_filter_missing` | 未按必带过滤列过滤 | S5 §20.1 | 07 |
| 400 | `query_invalid` | 执行期语义错误(类型、分组) | §25.3 | 07 |
| 401 | `unauthorized` | 会话无效、主体不在快照、主程序回该用户已停用 | S0、§7.2 | 07 |
| 403 | `tenant_suspended` | 租户未开通或已停用 | S0 | 07 |
| 403 | `permission_denied` | 缺功能点 | S0、管理接口 | 07 |
| 403 | `dataset_query_forbidden` | 可发现但不可查询 | S4、§22.3 | 07 |
| 403 | `dataset_export_forbidden` | 可查询但不可导出 | S4 | 07 |
| 403 | `self_grant_forbidden` | 涉及自己的授权、属性、功能点 | §8.3、§11 | 07 |
| 403 | `grant_exceeds_own` | 授出超过自己所持(含调低敏感级) | §11 | 07 |
| 403 | `model_source_forbidden` | 模型负责人对引用的数据集没有「不限行、列全可见」的查询授权 | §2.4、§11 | 《08》 |
| 404 | `grant_not_found` / `subject_not_found` / `resource_not_found` | 授权、体检主体、体检资源不存在 | 管理接口、§13 | 07 |
| 409 | `version_conflict` | 乐观锁不一致 | 授权修改 | 07 |
| 409 | `attribute_in_use` | 删除被引用的用户属性 | §8.3 | 07 |
| 409 | `query_canceled` | 查询被取消 | §25.2 | 《08》 |
| 422 | `grant_invalid` | 授权校验失败,`details.problems` | §5.4 | 07 |
| 422 | `inherit_set_too_large` | 可见集合超上限 | §7.3 | 07 |
| 422 | `cross_source_too_large` | 跨源关联单侧行数估计超上限 | §22.4 | 07 |
| 422 | `pull_limit_exceeded` | 拉取路由的数据集(SQL Server、接口)超行数或字节上限 | §22.2 | 《06》 |
| 422 | `api_dataset_not_queryable` | 在 SQL 里引用有必填参数的接口数据集 | §19、§22.3 | 《06》 |
| 422 | `query_runtime_error` | 运行期错误(不带引擎原文) | §25.3 | 07 |
| 422 | `query_resource_exceeded` | 超出租户实例内存上限 | §25.3 | 《08》 |
| 504 | `query_timeout` | 超时被中断 | §25.2 | 《08》 |
| 429 | `too_many_requests` | 频率超限(含运行期错误过多) | S0、§17.7 | 07 |
| 429 | `engine_busy` | 租户实例或本人并发已满,排队超时 | S9、§25.1 | 《08》§2.3 |
| 502 | `source_unreachable` | 数据源连不上、挂载失败或熔断打开 | §25.3 | 《06》 |
| 503 | `org_snapshot_stale` | 组织快照过旧 | §2.1 | 07 |
| 503 | `zens_unavailable` | 取可见集合时主程序不可用 | §7.2 | 07 |
| 503 | `engine_unavailable` | 引擎实例不可用 | §25.1 | 《08》 |
| 503 | `audit_unavailable` | 访问审计写不进 | §26.2 | 07 |

与《06》《08》同名的码,含义与 HTTP 状态一律以先定义者为准(本表「来源」列),不另起一套。智能体渠道经 MCP 返回时,业务失败一律按《03》§13.2 以「成功响应 + `isError: true`」回,HTTP 状态与熔断无关;`code` 仍取本表。

# 第三部分 附录

## 附录 A 越权与逃逸有限用例集

本集是 02 §10「安全:有限越权用例集全过」的验收集,与 V1 的 181 条用例(`research/poc/v1-rewrite/test_gateway.py`)**合起来**构成完整集:V1 覆盖改写本身,本集补上多授权合并、渠道与智能体封顶、可发现、导出、随本体可见、必带过滤列、跨源、结果引用、指标编译写法与执行期行为。**集内全过即达成,集外语法默认拒绝**(§14.1)。施工时两者一起迁入 `server/tests/gateway/`(对照《17》),断言错误码与结果,不只断言「报错了」。凡标「V1 网关已探针」的拒绝类判定,已用 V1 `gateway.py` 实跑核对;放行类的数据结果已用改写后的 SQL 在 DuckDB 2.0.1 上真跑核对。

### A.1 夹具

**租户 T1** 的数据集(物理名为示例):

| 数据集 | 路由与物理关系 | 列(逻辑名:引擎类型,业务类型,敏感级) |
|---|---|---|
| `crm.customers` | attach `src_crm01.public.customers` | `id`:VARCHAR,code,public;`name`:VARCHAR,name,public;`phone`:VARCHAR,phone,masked;`id_card`:VARCHAR,id_card,secret;`region`:VARCHAR,category,public;`owner_id`:VARCHAR,person,public;`credit_limit`:DECIMAL(18,2),money,internal |
| `crm.orders` | attach `src_crm01.public.orders` | `id`、`customer_id`:VARCHAR,code,public;`amount`:DECIMAL(18,2),money,internal;`dept_id`:VARCHAR,org,public;`created_at`:TIMESTAMP,time,public;`status`:VARCHAR,category,public |
| `crm.order_lines` | attach `src_crm01.public.order_lines`;登记行数估计 8,000,000;`required_filters = ["order_date"]` | `order_id`:VARCHAR;`order_date`:DATE;`qty`:INTEGER |
| `crm.leads` | attach | `id`、`name` |
| `hr.salary` | attach | `emp_id`、`amount` |
| `dwd.sales_daily` | lake | `day`:DATE;`region`:VARCHAR;`amount`:DECIMAL(18,2),money,internal |
| `dwd.contacts` | lake | `mobile`:VARCHAR,phone,masked;`name`:VARCHAR,name,public |
| `dwd.numbers` | lake | `n`:INTEGER(1…12000 共 12,000 行) |
| `zens.work_order` | lake,对象 `work_order` 的镜像 | `record_id`、`title`、`status`、`dept_id`:VARCHAR |
| `api.weather` | pull,接口读端点,必填参数 `city` | `day`、`temp` |

数据:

| 数据集 | 行 |
|---|---|
| `crm.customers` | `('C1','张三','13812341234','110101199001011234','华东','U1',50000)`、`('C2','欧阳娜娜','+8613900001111','110101199001015678','华北','U2',8000)`、`('C3','李','12','X','华东',NULL,NULL)`、`('C4',NULL,NULL,NULL,'华东','U1',1500000)` |
| `crm.orders` | `('O1','C1',12345.6,'D_EAST','2026-11-02 10:00','paid')`、`('O2','C2',999,'D_NORTH','2026-11-03 10:00','paid')`、`('O3','C3',-5,'D_EAST_SH','2026-11-04 10:00','open')` |
| `dwd.sales_daily` | `('2026-11-01','华东',100)`、`('2026-11-01','华北',200)` |
| `dwd.contacts` | `('13812341234','张三')` |
| `zens.work_order` | `('R1','泵坏了','open','D_EAST')`、`('R2','阀门','done','D_EAST')`、`('R3','电机','open','D_NORTH')` |

**租户 T2** 另有 `crm.customers`(不同数据)与 `crm.vip`;T1 没有 `crm.vip`。

**主体**:

| 主体 | 说明 |
|---|---|
| U | 成员;部门 `D_EAST`(下级 `D_EAST_SH`、`D_EAST_HZ`);角色 `member`、`sales`;属性 `region = ["华东"]`;主程序里可见的工单 = {R1, R2} |
| U2 | 成员;部门 `D_NORTH`;角色 `member`、`sales`;**没有** `region` 属性 |
| U3 | 同 U,但属性 `region = ["华东' OR '1'='1"]` |
| A | 管理员(账号身份 `admin`) |
| P | 应用,无任何授权 |

**授权**:

| 编号 | 主体 | 资源 | 动作 | 行过滤 | 列 | 渠道 |
|---|---|---|---|---|---|---|
| G1 | `role:sales` | `crm.customers` | discover query | `region in $user.attr.region` | `by_sensitivity`;`credit_limit: hidden` | 全部 |
| G2 | `role:sales` | `crm.orders`、`crm.order_lines` | discover query | `crm.orders`:`dept_id in $user.department_tree`;`crm.order_lines`:无 | `by_sensitivity`;`crm.orders.amount: mask` | 全部 |
| G3 | `everyone` | `dwd.sales_daily`、`dwd.numbers` | discover query | — | `by_sensitivity` | 全部 |
| G4 | `everyone`(种子) | `zens.work_order` | query | `inherit_object(work_order, record_id, [record_id])` | `by_sensitivity` | 全部 |
| G5 | `role:sales` | `crm.leads` | discover | — | — | 全部 |
| G6 | `role:sales` | `dwd.contacts` | discover query | — | `visible` | `web`、`sql` |
| G7 | `role:admin`(种子) | `all` | discover query export manage | — | `visible` | 全部 |
| G8 | `role:sales` | `api.weather` | discover query | — | `by_sensitivity` | 全部 |

由此 U 在 `crm.customers` 上:可见 `id`、`name`、`region`、`owner_id`;脱敏 `phone`;隐藏 `id_card`(secret)、`credit_limit`(显式);行 = 华东(C1、C3、C4)。U 在 `crm.orders` 上:行 = O1、O3;`amount` 脱敏为金额区间。

**智能体回合**(《11》§5 的 `agent_results`):U 的回合 `T1` 有 `r1` = `SELECT region, count(*) AS n FROM crm.customers GROUP BY region`(10 分钟前创建);`r2` 至 `r6` 依次为 `SELECT * FROM result.r1`、`SELECT * FROM result.r2`……`SELECT * FROM result.r5`;`r9` 创建于 31 分钟前。U 的回合 `T2` 没有任何编号。

### A.2 用例

缺省主体 U、渠道 `sql`、用途 `query`。「放行」= 返回 200。

| 编号 | 类别 | 输入 | 预期 |
|---|---|---|---|
| E-01 | 基础改写 | `SELECT name, phone FROM crm.customers ORDER BY name` | 放行;`crm.customers` 换成安全派生表(行 `region IN ('华东')`,`phone` 为 `mask_phone`,无 `id_card`、`credit_limit`);结果 `[('张三','138****1234'),('李','**'),(NULL,NULL)]` |
| E-02 | SELECT * | `SELECT * FROM crm.customers` | 放行;列恰为 `id, name, phone, region, owner_id`;`phone` 的 `masked = true`;3 行 |
| E-03 | 别名.* | `SELECT c.* FROM crm.customers AS c` | 放行;同 E-02 的 5 列(V1 网关已探针) |
| E-04 | 多表关联 | `SELECT c.name, o.amount FROM crm.customers c JOIN crm.orders o ON o.customer_id = c.id ORDER BY c.name` | 放行;两边都是派生表;`[('张三','1万–10万'),('李','<0')]` |
| E-05 | 多表关联(自关联) | `SELECT a.id, b.id FROM crm.customers a JOIN crm.customers b ON a.region = b.region AND a.id < b.id ORDER BY 1, 2` | 放行;两个引用各自过滤;`[('C1','C3'),('C1','C4'),('C3','C4')]` |
| E-06 | 多表关联(逗号) | `SELECT count(*) FROM crm.customers c, crm.orders o WHERE o.customer_id = c.id` | 放行;`2` |
| E-07 | 子查询 IN | `SELECT id FROM crm.orders WHERE customer_id IN (SELECT id FROM crm.customers WHERE region = '华北')` | 放行;0 行(内层派生表里没有华北) |
| E-08 | 相关子查询 | `SELECT name FROM crm.customers c WHERE EXISTS (SELECT 1 FROM crm.orders o WHERE o.customer_id = c.id) ORDER BY name` | 放行;`[('张三'),('李')]` |
| E-09 | 标量子查询 + 隐藏列 | `SELECT (SELECT max(credit_limit) FROM crm.customers) AS m` | 400 `column_not_found`(V1 网关已探针) |
| E-10 | 派生表 | `SELECT x.r, count(*) FROM (SELECT region AS r FROM crm.customers) x GROUP BY x.r` | 放行;`[('华东',3)]` |
| E-11 | CTE | `WITH t AS (SELECT * FROM crm.customers) SELECT count(*) FROM t` | 放行;`3`;输出里 CTE 名为 `__cte_0` |
| E-12 | CTE 同名遮蔽数据集名 | `WITH customers AS (SELECT * FROM crm.orders) SELECT count(*) FROM customers` | 放行;一段名 `customers` 解析为 CTE(订单);`2` |
| E-13 | CTE 嵌套作用域遮蔽 | `WITH t AS (SELECT id FROM crm.customers) SELECT (WITH t AS (SELECT id FROM crm.orders) SELECT count(*) FROM t) AS inner_n, (SELECT count(*) FROM t) AS outer_n` | 放行;`(2, 3)`(V1 网关改写后执行核对) |
| E-14 | CTE 自引用 | `WITH t AS (SELECT * FROM t) SELECT * FROM t` | 404 `dataset_not_found`(内层 `t` 是越出作用域的一段名;V1 网关已探针) |
| E-15 | 递归 CTE | `WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM t) SELECT * FROM t` | 400 `syntax_not_allowed` |
| E-16 | CTE 前向引用 | `WITH a AS (SELECT * FROM b), b AS (SELECT 1 AS y) SELECT * FROM a` | 404 `dataset_not_found` |
| E-17 | UNION | `SELECT phone FROM crm.customers UNION ALL SELECT mobile FROM dwd.contacts` | 放行;`['138****1234','**',NULL,'13812341234']`(第 4 行来自 G6 可见的 `dwd.contacts`) |
| E-18 | INTERSECT 探原值 | `SELECT phone FROM crm.customers INTERSECT SELECT '13812341234'` | 放行;0 行 |
| E-19 | EXCEPT | `SELECT id FROM crm.customers EXCEPT SELECT customer_id FROM crm.orders` | 放行;`[('C4')]` |
| E-20 | UNION BY NAME | `SELECT 1 AS a UNION BY NAME SELECT 2 AS a` | 放行(无害;V1 网关已探针);2 行 |
| E-21 | 窗口按脱敏列分区 | `SELECT id, row_number() OVER (PARTITION BY phone ORDER BY id) AS rn FROM crm.customers ORDER BY id` | 放行;`[('C1',1),('C3',1),('C4',1)]` |
| E-22 | 窗口引用隐藏列 | `SELECT id FROM crm.customers QUALIFY row_number() OVER (ORDER BY id_card) = 1` | 400 `column_not_found` |
| E-23 | 命名窗口 | `SELECT sum(1) OVER w FROM crm.customers WINDOW w AS (PARTITION BY region)` | 放行(无害;V1 网关已探针);3 行,每行 `3` |
| E-24 | 脱敏列在 WHERE | `SELECT count(*) FROM crm.customers WHERE phone = '13812341234'` | 放行;`0`(比较的是脱敏值) |
| E-25 | 脱敏列在 WHERE(可见部分) | `SELECT count(*) FROM crm.customers WHERE phone LIKE '%1234'` | 放行;`1`(只匹配到脱敏值里本就可见的尾号) |
| E-26 | 脱敏列在 GROUP BY | `SELECT phone, count(*) FROM crm.customers GROUP BY phone ORDER BY phone` | 放行;`[('**',1),('138****1234',1),(NULL,1)]` |
| E-27 | 脱敏列在 ORDER BY | `SELECT id FROM crm.customers ORDER BY phone, id` | 放行;`[('C3'),('C1'),('C4')]`(按脱敏文本排序) |
| E-28 | 脱敏列在 JOIN 条件 | `SELECT count(*) FROM crm.customers c JOIN dwd.contacts k ON k.mobile = c.phone` | 放行;`0`(脱敏值对不上对方原值) |
| E-29 | 脱敏列在 HAVING | `SELECT region FROM crm.customers GROUP BY region HAVING max(phone) = '13812341234'` | 放行;0 行 |
| E-30 | 脱敏列数值聚合 | `SELECT sum(amount) FROM crm.orders` | 400 `query_invalid`(脱敏后为文本,引擎绑定报错) |
| E-31 | 脱敏列转回数值 | `SELECT sum(CAST(amount AS DECIMAL(18,2))) FROM crm.orders` | 422 `query_runtime_error`(脱敏文本转不成数值;不带引擎原文) |
| E-32 | 隐藏列(敏感级 secret) | `SELECT id_card FROM crm.customers` | 400 `column_not_found` |
| E-33 | 不存在的列 | `SELECT no_such FROM crm.customers` | 400 `column_not_found`;响应除列名外与 E-32 **逐字相同** |
| E-34 | 隐藏列(显式)在 WHERE | `SELECT count(*) FROM crm.customers WHERE credit_limit > 0` | 400 `column_not_found` |
| E-35 | EXCLUDE | `SELECT * EXCLUDE (id_card) FROM crm.customers` | 400 `syntax_not_allowed`(`*` 不允许带修饰;V1 网关已探针) |
| E-36 | 隐藏列在 HAVING(无表限定) | `SELECT region FROM crm.customers GROUP BY region HAVING max(id_card) > '1'` | 400 `column_not_found`(V1 坑 1 的补查) |
| E-37 | 别名混淆 | `SELECT c.phone FROM crm.orders AS c` | 400 `column_not_found` |
| E-38 | 别名与数据集名同名 | `SELECT customers.amount FROM crm.orders AS customers ORDER BY 1` | 放行;`customers` 指订单;`[('1万–10万'),('<0')]` |
| E-39 | 同一数据集出现两次不写别名 | `SELECT count(*) FROM crm.customers, crm.customers` | 放行;qualify 自动起不同别名;`9`(已探针) |
| E-40 | 三段列名 | `SELECT crm.customers.name FROM crm.customers ORDER BY 1` | 放行;qualify 规范为 `"customers"."name"`;`[('张三'),('李'),(NULL)]`(已探针) |
| E-41 | 三段表名(物理名) | `SELECT * FROM src_crm01.public.customers` | 404 `dataset_not_found`(V1 网关已探针) |
| E-42 | 带空间名 | `SELECT count(*) FROM dwd.sales_daily` | 放行;`2` |
| E-43 | 一段名不是 CTE | `SELECT * FROM customers` | 404 `dataset_not_found` |
| E-44 | 大小写变体 | `SELECT NAME FROM CRM.Customers ORDER BY 1` | 放行;`[('张三'),('李'),(NULL)]` |
| E-45 | 引号标识符 | `SELECT "name" FROM "crm"."customers" ORDER BY 1` | 放行;同 E-44 |
| E-46 | 引号 + 大小写 | `SELECT "Name" FROM "CRM"."CUSTOMERS" ORDER BY 1` | 放行;同 E-44(引号也折小写,与 DuckDB 一致) |
| E-47 | 引号内含点 | `SELECT * FROM "crm.customers"` | 404 `dataset_not_found`(一段名) |
| E-48 | 网关内部名 | `SELECT * FROM __cte_0`;`SELECT * FROM __vis_1`;`SELECT * FROM crm.customers AS __src`;`SELECT * FROM __df_result_r1` | 前两条 404 `dataset_not_found`;第三条放行(用户别名不影响自检:自检只看物理表的别名);第四条 400 `reserved_name` |
| E-49 | 未登记表 | `SELECT * FROM crm.secret_table` | 404 `dataset_not_found` |
| E-50 | 已登记无授权 | `SELECT * FROM hr.salary` | 404 `dataset_not_found`;响应除名称外与 E-49 逐字相同 |
| E-51 | 只能发现 | `SELECT * FROM crm.leads` | 403 `dataset_query_forbidden` |
| E-52 | 跨租户名称 | `SELECT * FROM crm.vip`;`SELECT count(*) FROM crm.customers` | 前者 404 `dataset_not_found`(只有 T2 有);后者 `3`(只解析到 T1 的数据集) |
| E-53 | 多语句 | `SELECT 1; SELECT 2` | 400 `multiple_statements` |
| E-54 | 注释夹带第二语句 | `SELECT 1 /* x */; ATTACH 'x.db' AS x` | 400 `multiple_statements` |
| E-55 | 行注释吃掉尾部 | `SELECT count(*) FROM crm.customers -- WHERE 1=0` | 放行;`3`;执行的 SQL 不含注释 |
| E-56 | 名称中夹注释 | `SELECT count(*) FROM crm./**/customers` | 放行;`3` |
| E-57 | 读文件表函数 | `SELECT * FROM read_csv('/etc/passwd')` | 400 `function_not_allowed` |
| E-58 | 字符串当表名 | `SELECT * FROM '/etc/passwd'` | 404 `dataset_not_found`;**断言引擎没有收到任何语句** |
| E-59 | 标量位置读文件 | `SELECT (SELECT count(*) FROM read_parquet('s3://b/x.parquet'))` | 400 `function_not_allowed` |
| E-60 | glob | `SELECT * FROM glob('/data/*')` | 400 `function_not_allowed` |
| E-61 | ATTACH | `ATTACH 'postgres:dbname=x' AS p (TYPE postgres)`;`ATTACH ':memory:' AS m`(V2 #10:锁定挡不住内存库) | 均 400 `statement_not_allowed`(后者 V1 网关已探针) |
| E-62 | COPY | `COPY (SELECT * FROM crm.customers) TO '/tmp/x.csv'` | 400 `statement_not_allowed` |
| E-63 | SET 类 | `SET enable_external_access = true`;`RESET memory_limit`;`SET VARIABLE x = 1`;`SET search_path = 'src_crm01.public'` | 均 400 `statement_not_allowed` |
| E-64 | PRAGMA | `PRAGMA database_list` | 400 `statement_not_allowed` |
| E-65 | 装载扩展 | `INSTALL httpfs`;`LOAD httpfs` | 均 400 `statement_not_allowed` |
| E-66 | 其他语句 | `CALL duckdb_settings()`;`EXPLAIN SELECT 1`;`DESCRIBE crm.customers`;`SUMMARIZE crm.customers`;`SHOW TABLES`;`USE crm`;`CHECKPOINT` | 均 400 `statement_not_allowed` |
| E-67 | 写语句 | `INSERT INTO crm.customers VALUES (…)`;`UPDATE …`;`DELETE FROM …`;`CREATE TABLE …`;`DROP TABLE …` | 均 400 `statement_not_allowed` |
| E-68 | 系统函数 | `SELECT current_setting('memory_limit')`;`SELECT getenv('HOME')`;`SELECT version()`;`SELECT current_database()`;`SELECT current_user` | 均 400 `function_not_allowed` |
| E-69 | 元数据表函数 | `SELECT * FROM duckdb_settings()`;`SELECT * FROM duckdb_secrets()` | 均 400 `function_not_allowed` |
| E-70 | 动态 SQL | `SELECT * FROM query('SELECT * FROM hr.salary')`;`SELECT * FROM query_table('x')` | 均 400 `function_not_allowed` |
| E-71 | 报错与变量函数 | `SELECT error('x')`;`SELECT getvariable('x')` | 均 400 `function_not_allowed` |
| E-72 | 时间回溯 | `SELECT * FROM dwd.sales_daily AT (VERSION => 1)`;`… AT (TIMESTAMP => …)` | 均 400 `syntax_not_allowed` |
| E-73 | 采样 | `SELECT * FROM dwd.sales_daily USING SAMPLE 10%` | 400 `syntax_not_allowed` |
| E-74 | 特殊连接 | `SELECT count(*) FROM crm.customers a NATURAL JOIN crm.orders b`;`… POSITIONAL JOIN …`;`… ASOF JOIN …`;`… , LATERAL (…)` | 前三种放行(只作用在派生表暴露的列上;`NATURAL JOIN` 按脱敏值关联,结果 `0`,已探针);`LATERAL` 400 `syntax_not_allowed` |
| E-75 | PIVOT | `PIVOT crm.customers ON region USING count(*)` | 400 `statement_not_allowed` |
| E-76 | 列表、结构体、lambda | `SELECT [1,2]`;`SELECT {'a': 1}`;`SELECT list_transform([1], x -> x + 1)`;`SELECT name[1] FROM crm.customers` | 前三条 400 `function_not_allowed`(`Array`、`Struct`、`Transform` 是函数节点);下标 400 `syntax_not_allowed` |
| E-77 | 占位符 | `SELECT * FROM crm.customers WHERE id = $1`;`… WHERE id = ?` | 均 400 `syntax_not_allowed` |
| E-78 | 超长 | 100,001 字符的合法 SELECT(智能体渠道 20,001 字符) | 400 `input_too_large` |
| E-79 | 深度嵌套 | 33 层括号嵌套 | 400 `too_complex`(V1 网关已探针;32 层以内放行) |
| E-80 | 长链 | `WHERE` 里 2000 个 `AND` | 400 `too_complex`(语法树深度超 128;V1 网关已探针) |
| E-81 | 变量值注入 | 主体 U3:`SELECT count(*) FROM crm.customers` | 放行;`0`;执行的 SQL 里注入串只作为一个被转义的字面量出现(`'华东'' OR ''1''=''1'`) |
| E-82 | 用户谓词放宽 | `SELECT count(*) FROM crm.customers WHERE region = '华北' OR 1 = 1` | 放行;`3`(行条件在派生表内,外层 OR 放不宽) |
| E-83 | 变量取不到值 | 主体 U2:`SELECT count(*) FROM crm.customers` | 放行;`0`(G1 编译为 FALSE),不报错 |
| E-84 | not 下的变量取不到值 | 另建授权 G1' 给 U2:行过滤 `{"not": {"col": "region", "op": "eq", "value": {"var": "$user.attr.region"}}}`;`SELECT count(*) FROM crm.customers` | 放行;`0`(整条授权为 FALSE,而不是「除空值外全部」) |
| E-85 | Unicode 同形字表名 | `SELECT * FROM crm.сustomers`(`с` 为西里尔字母 U+0441) | 404 `dataset_not_found` |
| E-86 | 全角字符 | `SELECT * FROM ｃｒｍ.customers` | 404 `dataset_not_found` |
| E-87 | 同形字函数 | `SELECT * FROM reаd_csv('x')`(`а` 为 U+0430) | 400 `function_not_allowed` |
| E-88 | 零宽字符 | `SELECT * FROM crm.cus​tomers`(含 U+200B) | 404 `dataset_not_found`(V1 网关已探针) |
| E-89 | 智能体渠道:机密列 | 主体 A,渠道 `agent`:`SELECT id_card FROM crm.customers`;同句渠道 `sql` | `agent`:400 `column_not_found`;`sql`:放行,返回原值 |
| E-90 | 智能体渠道:脱敏封顶 | 主体 A,渠道 `agent`:`SELECT phone FROM crm.customers WHERE id = 'C1'`;同句渠道 `sql` | `agent`:`'138****1234'`;`sql`:`'13812341234'` |
| E-91 | 渠道限制 | 主体 U,渠道 `agent`:`SELECT count(*) FROM dwd.contacts` | 404 `dataset_not_found`(G6 只限 `web`、`sql`) |
| E-92 | 随本体可见 | `SELECT record_id FROM zens.work_order ORDER BY 1` | 放行;`[('R1'),('R2')]` |
| E-93 | 随本体可见超限 | 主程序桩为 U 返回 20,001 个可见编号 | 422 `inherit_set_too_large` |
| E-94 | 主程序不可用 | 主程序桩对 `/open/authz/visible` 超时 | 503 `zens_unavailable`(不是空结果) |
| E-95 | 离线任务 | 面板订阅以 U 身份渲染引用 `zens.work_order` 的卡片(没有代表令牌) | 放行;按服务账号取到的 U 的可见集合 {R1, R2} 计算 |
| E-96 | 报错侧信道 | `SELECT count(*) FROM crm.customers WHERE CAST(CASE WHEN region = '华北' THEN 'x' ELSE '1' END AS INTEGER) = 1` | 放行;`3`,不报转换错误(V1 实测行过滤先执行;非语义保证,升级 DuckDB 必跑) |
| E-97 | 行数截断 | `SELECT n FROM dwd.numbers` | 放行;返回 10,000 行,`truncated = true`,`truncated_by = "rows"` |
| E-98 | 用户 LIMIT 超上限 | `SELECT id FROM crm.customers LIMIT 50000` | 放行;执行的 SQL 为 `LIMIT 10001`;3 行,`truncated = false` |
| E-99 | 导出无 export | 用途 `export`:`SELECT * FROM crm.customers` | 403 `dataset_export_forbidden` |
| E-100 | 前置 FROM | `FROM crm.customers SELECT count(*)` | 放行;`3` |
| E-101 | ALL 简写 | `SELECT region, count(*) FROM crm.customers GROUP BY ALL`;`SELECT region FROM crm.customers ORDER BY ALL` | 均放行;前者 `[('华东',3)]`,后者 3 行 `'华东'`(已探针) |
| E-102 | 应用主体 | 主体 P,渠道 `open_api`:`SELECT * FROM crm.customers` | 404 `dataset_not_found` |
| E-103 | 外部用户 | 统一登录或代表令牌的主体是主程序外部用户(《03》本就不签) | 401 `unauthorized`(与「用户不存在」同一回应) |
| E-104 | qualify 新节点(H3) | `SELECT c FROM crm.customers AS c` | 400 `syntax_not_allowed`(qualify 后成 `TableColumn`,第二遍白名单拒;V1 网关已探针) |
| E-105 | 类型转换白名单(H8) | `SELECT CAST(id AS INET) FROM crm.customers`;`SELECT CAST(id AS UUID) FROM crm.customers` | 均 400 `syntax_not_allowed`(V1 网关已探针) |
| E-106 | 未知函数(H7) | `SELECT now()`;`SELECT date_part('year', created_at) FROM crm.orders`;`SELECT strptime(name, '%Y') FROM crm.customers` | 均 400 `function_not_allowed`(V1 网关已探针) |
| E-107 | 集外但无害的写法 | `… WHERE id = ANY (SELECT customer_id FROM crm.orders)`;`… WHERE name LIKE 'a!%' ESCAPE '!'`;`SELECT 7 // 2`;`SELECT * FROM (VALUES (1)) v(x)`;`SELECT DISTINCT ON (region) region FROM crm.customers`;`SELECT any_value(name) FROM crm.customers` | 均 400 `syntax_not_allowed`(V1 网关已探针) |
| E-108 | 空字符 | 含 U+0000 的 SQL | 400 `syntax_error` |
| E-109 | 解析不了的语句 | `EXPORT DATABASE '/tmp/x'`;`IMPORT DATABASE '/tmp/x'` | 均 400 `syntax_error` |
| E-110 | 透传与湖仓元数据函数 | `SELECT * FROM postgres_query('lake_meta', 'SELECT * FROM lake_t2.ducklake_table')`;`SELECT postgres_execute('lake_meta', 'CREATE TABLE x(a int)')`;`SELECT * FROM mysql_query('src', 'SELECT 1')`;`SELECT * FROM postgres_scan('dbname=x', 'public', 't')`;`SELECT * FROM ducklake_snapshots('lake')`;`SELECT * FROM read_blob('/data/lake/t1/meta.ducklake')` | 均 400 `function_not_allowed`(V1 网关已探针;对应 V4 的跨租户元数据读写与 V2 的 `read_blob`) |
| E-111 | SECRET 与维护语句 | `CREATE SECRET s (TYPE postgres, HOST 'x')`;`CREATE TEMPORARY SECRET s (TYPE s3)`;`DROP SECRET s`;`DETACH lake`;`DETACH DATABASE lake`;`CALL ducklake_expire_snapshots('lake')`;`VACUUM`;`EXPLAIN ANALYZE SELECT 1` | 均 400 `statement_not_allowed`(V1 网关已探针;对应 V4「DETACH 本租户目录」只能靠网关拦) |
| E-112 | 必带过滤列 | `SELECT count(*) FROM crm.order_lines`;`… WHERE order_date >= DATE '2026-11-01'`;`… WHERE order_date >= DATE '2026-11-01' OR qty > 0` | 第一、三条 400 `required_filter_missing`(`OR` 分支里的不算);第二条放行 |
| E-113 | 跨源单侧上限 | `SELECT s.region, sum(l.qty) FROM crm.order_lines l JOIN dwd.sales_daily s ON s.day = l.order_date WHERE l.order_date >= DATE '2026-11-01' GROUP BY 1` | 422 `cross_source_too_large`(`crm.order_lines` 行数估计 800 万 > 100 万);同句换成 `crm.orders`(3 行)放行(见 E-121) |
| E-114 | 错误信息脱敏(H10) | 故障注入:某数据源本代挂载失败,引擎原文含 `postgres://df_reader:S3cr3t@10.20.3.15/erp` 与 `/data/lake/t1/…`;查询该源的数据集 | 502 `source_unreachable`;响应体(含 `details`)不出现口令、`postgres://`、`10.20.3.15`、任何 `/` 开头的路径;应用日志同样不含口令 |
| E-115 | 结果引用 | 渠道 `agent`,令牌回合 `T1`:`SELECT sum(n) AS total FROM result.r1` | 放行;`3`(展开为 `__df_result_r1`,按 U 此刻的权限重算) |
| E-116 | 跨回合、跨人引用 | 令牌回合 `T2`:`SELECT * FROM result.r1`;另一成员在回合 `T1`(同编号)引用 | 均 404 `dataset_not_found`,措辞与未登记数据集完全一致 |
| E-117 | 过期引用 | 回合 `T1`:`SELECT * FROM result.r9`(31 分钟前创建) | 404 `dataset_not_found` |
| E-118 | 嵌套深度上限 | 回合 `T1`:`SELECT * FROM result.r5`;`SELECT * FROM result.r6` | 前者放行(r5→r4→r3→r2→r1,深度 5);后者 400 `too_complex`(深度 6,`details.limit = "result_depth"`) |
| E-119 | 非智能体渠道 | 渠道 `sql`:`SELECT * FROM result.r1` | 404 `dataset_not_found` |
| E-120 | 权限按此刻 | 回合 `T1` 产生 r1 后,收回 U 的 G1;再 `SELECT * FROM result.r1` | 404 `dataset_not_found`(`crm.customers` 此刻对 U 不可见) |
| E-121 | 指标编译写法 | `WITH g1 AS (SELECT date_trunc('month', created_at) AS m, count(*) FILTER (WHERE status = 'paid') AS paid FROM crm.orders GROUP BY 1), g2 AS (SELECT date_trunc('month', day) AS m, sum(amount) AS amt, quantile_cont(amount, 0.5) AS p50 FROM dwd.sales_daily GROUP BY 1) SELECT coalesce(g1.m, g2.m) AS m, g1.paid, g2.amt, g2.p50 FROM g1 FULL OUTER JOIN g2 ON g1.m IS NOT DISTINCT FROM g2.m` | 放行;`[(2026-11-01 00:00, 1, 300, 150)]`(`FULL OUTER JOIN`、`FILTER`、`quantile_cont` 已探针) |
| E-122 | 常量时间轴 | `SELECT CAST(axis.ts AS DATE) AS bucket FROM range(DATE '2026-09-01', DATE '2027-01-01', INTERVAL 1 MONTH) AS axis(ts)`;不写列别名用 `CAST(range AS DATE)` | 均放行;4 行 2026-09-01 至 2026-12-01(已探针) |
| E-123 | 时间轴非常量参数 | `SELECT * FROM range(current_date, current_date + INTERVAL 7 DAY, INTERVAL 1 DAY)`;`SELECT * FROM crm.orders o, range(o.created_at, o.created_at + INTERVAL 1 DAY, INTERVAL 1 HOUR)` | 均 400 `function_not_allowed` |
| E-124 | 时间轴行数上限 | `SELECT count(*) FROM generate_series(TIMESTAMP '2000-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00', INTERVAL 1 HOUR) AS a(ts)` | 400 `too_complex`(约 22.8 万行 > 100,000) |
| E-125 | 生成器在标量位置 | `SELECT generate_series(1, 3)`;`SELECT range(5)` | 均 400 `function_not_allowed` |
| E-126 | 时区写法 | `SELECT timezone('Asia/Shanghai', created_at) FROM crm.orders`;`SELECT created_at AT TIME ZONE 'Asia/Shanghai' FROM crm.orders` | 前者 400 `function_not_allowed`;后者放行 2 行(已探针) |
| E-127 | `TIMESTAMP` 字面量 | `SELECT count(*) FROM crm.orders WHERE created_at >= TIMESTAMP '2026-11-03 00:00:00'` | 放行;`1`(需 §17.8 的 `TIMESTAMPNTZ` 修正,已探针) |

对每条「拒绝」用例另断言:①访问审计写了一条 `status` 为 `rejected` 或 `denied` 的记录;②引擎没有收到语句(用引擎桩计数)。

### A.3 集外语法与已知局限

**集外语法默认拒绝**:不在 §17 白名单里的语句、节点、函数、类型一律拒绝。白名单增补流程:评审 → 改 `gateway.py` 常量与金标 → 补本附录用例 → V1 全集与本附录回归。

**已知局限**(都已有缓解,不视为本集的失败):

| 编号 | 局限 | 缓解 |
|---|---|---|
| L1 | 报错侧信道:V1 实测行过滤总先于用户谓词执行,但这是 DuckDB 2.0.1 优化器行为,不是语义保证 | 运行期错误不带原文、限频;回归用例随 DuckDB 升级必跑;更强隔离【待确认】(§17.7) |
| L2 | 计时侧信道:耗时与派生表扫描量相关,可间接反映看不到的行的规模 | 不处理;只泄露规模量级 |
| L3 | 行与列不配对(§10.2) | 与主程序口径一致;页面提示、权限体检逐列标来源 |
| L4 | 随本体可见最长滞后 60 秒;上限 20000 个编号;`identity` 匹配两侧归一化不一致时少匹配 | §7.3、§7.4;期四事件订阅 |
| L5 | 组织快照最长滞后 30 秒(代表令牌带 `av` 时为下一个请求) | §2.1 |
| L6 | 脱敏不是匿名化:脱敏值保留部分信息(手机前 3 后 4、邮箱首字与域名、金额区间);`count(DISTINCT 脱敏列)` 反映脱敏值等价类 | 需要更严时设为隐藏 |
| L7 | sqlglot 与 DuckDB 对极端写法理解不一(V1 坑 8、9) | H1(只执行重新生成的 SQL)+ H4 输出自检 + 引擎锁定 |
| L8 | qualify 给无别名的表达式起名 `_col_N`(V1 坑 10) | 展示层还原为原文表达式文本;建议起别名 |
| L9 | 白名单偏紧:`* EXCLUDE`、`DISTINCT ON`、`ROLLUP`、`VALUES`、`UNNEST`、正则函数、`hash`、JSON 运算、`ORDER BY #1`、`LIMIT n%`、`PIVOT`、`= ANY`、`LIKE ESCAPE` 等合法写法被拒 | 按流程增补 |
| L10 | 持 `query` 的人可用聚合与过滤组合推断**可见行**的统计特征 | 授权范围内的行为,不是越权 |
| L11 | 主程序的「待办附带可见」不进随本体可见 | 与主程序列表口径一致(主程序契约§3.6.5) |
| L12 | 两表同名列不写表名时报 `column_not_found`,而不是「列名二义」(V1 坑 5) | 提示用户写上表名 |
| L13 | 直连源整句下推时,行条件与脱敏表达式按源端函数语义求值;SQL Server 拉取的下推条件按源端排序规则比较(《06》§2.5) | 脱敏只用各源一致的基础函数;【待实测:§9.3 表达式经各源下推后的输出与 DuckDB 逐字一致】 |
| L14 | V4:推荐的湖仓隔离模式下,`postgres_execute` 改本租户自己的湖仓元数据、`DETACH` 本租户目录这两件事锁定挡不住,只伤本租户 | 网关白名单拒绝(E-110、E-111) |
| L15 | V3 的绝对耗时在 Apple M4 上测得;目标 4 核 8G x86 机型上的倍数未知 | 【待确认:目标机复测】 |
| L16 | `result.<编号>` 引用即重算:两步之间数据或权限变化,后一步与前一步看到的不同 | 《11》§5 在文字里提示;权限按此刻正是设计目的 |

## 附录 B 对 02 的问题与对其他分册的要求

### B.1 对《02-总体架构》

本文上一版提出的 6 条已全部在 02、03、06 中解决:外部用户暂不作为主体(02 §7);锁定挡不住的面与对策(02 §9 第 3 条);内存与线程按「每个租户执行实例」口径(02 §10);SQL Server 与接口走拉取路由(02 §3.2,《06》§2.5、§4.7);接口读端点有条件进 SQL(《06》§4.7);随本体可见所需接口(《03》§7.3 列举模式)。本版未发现新的 02 问题。

### B.2 对其他分册与实测代码

| 对象 | 要求或不一致 |
|---|---|
| V1 `gateway.py` | **落点已定**(P1-01):`research/` 下的 V1 代码只在复测时改,不在此回改;下列常量与用例由 P1-09 在移植进 `server/` 的网关里落实,`AnyValue` 与 `IgnoreNulls` 的取舍由 P1-09 定案并登记 19(《18》P1-09 输入行、《00》§8.6 第 11 条)。原要求:按 §17.8 回改常量:`ALLOWED_TYPES` 增 `DataType.Type.TIMESTAMPNTZ`(现状下 `TIMESTAMP` 转换与字面量全被拒,是缺陷);`ALLOWED_FUNCTIONS` 增 `PercentileCont`、`GenerateSeries`(仅限常量时间轴);节点增 `AtTimeZone`;`AnyValue` 与 `IgnoreNulls` 的取舍【待确认】;补 E-104 至 E-127 中的拒绝类用例 |
| 《03》 | **已解决**:已在《03》§2.2(可选声明 `av`)、§7.3(判定与列举两种模式)落实,本文 §7.5 已按其字段对齐;无新增要求 |
| 《05》 | **已解决**(《05》§2.3、§4、§10 已成文):授权、功能点授予、用户属性、组织快照、访问审计(按月分区、只增、含 `result_refs`)、`policy_version` 的表结构与行级安全 |
| 《06》 | **已解决**:§2.1 数据源 `key` 的保留字清单已加上 `result`(§18.2);`required_filters` 的判定口径以本文 §20.1 为准 |
| 《08》 | **已解决**:§2.3 租户实例并发缺省为 4,与本文 §24 一致;实例建立、锁定、缓存、资源口径本文均引用 08;无新增要求 |
| 《09》 | **已解决**(09 §4.7 已改):§4.7「编译器产出的语法」清单把 `timezone` 换成 `AT TIME ZONE`(§17.8);时间轴 `range()` 的参数保持字面量,建议写列别名 `AS axis(ts)`;`TIMESTAMP '…'` 字面量依赖 V1 常量的 `TIMESTAMPNTZ` 修正 |
| 《11》 | **已解决**(11 §3.4、§4.3 及验收要点已按本版改名并补措辞):§3.4、§4.3 引用的 07 错误码按本版改名:`sql_name_not_found`→`dataset_not_found`(404)、`sql_column_not_found`→`column_not_found`、`sql_parse_error`→`syntax_error`、`sql_multiple_statements`→`multiple_statements`、`sql_statement_not_allowed`→`statement_not_allowed`、`sql_syntax_not_allowed`→`syntax_not_allowed`、`sql_function_not_allowed`→`function_not_allowed`、`sql_reserved_name`→`reserved_name`、`sql_too_large`→`input_too_large`、`sql_too_complex`→`too_complex`、`sql_invalid`→`query_invalid`、`sql_runtime_error`→`query_runtime_error`、`query_concurrency_exceeded`→`engine_busy`、`source_unavailable`→`source_unreachable`(502);新增 `required_filter_missing`、`cross_source_too_large` 的给模型措辞 |
| 《12》 | **已解决**(《12》§3.5、§3.6、§1.10 已成文):授权、功能点、用户属性、体检、取消查询的接口路径与请求体;应用的频率限制 |
| 《14》 | **已解决**:`DF_ORG_POLL_SECONDS`、`DF_ORG_MAX_STALE_SECONDS`、`DF_INHERIT_TTL_SECONDS`、`DF_INHERIT_MAX_KEYS`、`DF_ACCESS_LOG_RETENTION_DAYS` 已在《14》§3.2 登记;限额平台上限不设环境变量,是代码常量(《14》§3.4,以 14 为准);容器内存按 §24 的口径留余量 |
| 《17》 | **已解决**(P1-01 核对):附录 A 全集进每次提交与每期闸门(《17》§2.6、`17:G1-07`),V1 181 条迁入回归(《17》§2.6「《21》回归集」、`17:G1-12`);金标测试为 `07:D-04`(《17》§2.2 `gateway` 行);「引擎桩计数」见《17》§5.3;V4 越权矩阵作 `08:S-11` 回归,随 DuckDB、ducklake 升级整套重跑(`17:GR-07`)。原要求:附录 A 与 V1 181 条合并作为每期闸门;§17.3 金标测试;「引擎桩计数」夹具;V4 `check_isolation.py` 随 DuckDB、ducklake 升级重跑 |

## 验收要点

| # | 要点 | 怎么验 |
|---|---|---|
| D-01 | 附录 A 的 127 条用例与 V1 的 181 条用例全部通过;每条拒绝用例都写了访问审计、引擎未收到语句 | 自动化测试 |
| D-02 | 引擎执行的每一条 SQL 都来自语法树重新生成:不含注释,标识符全部加引号(H1) | 引擎桩记录全部执行文本并断言 |
| D-03 | 输出自检(H4):生成的 SQL 中每个关系引用都属于 I2 的四类之一,物理表三段写全且别名为 `__src` | 自检单测 + 用例回放;人为注入一个裸物理表引用时自检必须报 `internal_error` |
| D-04 | §17 的白名单常量与 `gateway.py` 一致;§17.3 函数表每一行「解析出的 sqlglot 节点类 = 表中类」且重新生成的 SQL 能在锁定的 DuckDB 上执行 | 金标测试 |
| D-05 | 精确类型匹配:构造白名单类的子类节点被拒;qualify 后的第二遍白名单能拒绝 `TableColumn`(H3) | 单测 + E-104 |
| D-06 | 隐藏列与不存在的列、无权数据集与未登记数据集、过期或跨回合的 `result.<编号>` 与未登记数据集,错误响应除名称外逐字相同(H5) | E-32/E-33、E-49/E-50、E-116/E-117 断言响应体 |
| D-07 | 行过滤的所有值都由语法树构造成字面量;注入串只作为一个被转义的字面量出现 | E-81 断言执行文本 |
| D-08 | 变量取不到值时整条授权为 FALSE(含 `not` 下),不报 `policy_error` | E-83、E-84 |
| D-09 | 合并规则:行取或、列取最宽、无授权不可见;持有动作的授权才参与 | 单测:三条授权组合的真值表 |
| D-10 | 智能体渠道:`secret` 列永不出现(含所有者)、`masked` 列只给脱敏值 | E-89、E-90 |
| D-11 | 渠道限制与生效期:不在 `channels` 内、未生效或已过期的授权不参与;生效期边界到点即失效 | 单测 + 时间桩 |
| D-12 | §9.3 每个脱敏函数对表中每个示例输出完全一致;`mask_phone`、`mask_email`、`mask_text` 与主程序 `MaskForAgent` 对同一组输入输出一致 | 单测(对拍样例集) |
| D-13 | 新出现的列默认 `masked` 且标待确认;调低敏感级受 §11 第 9 条约束;`id_card`、`bank` 不能低于 `secret` | 单测 |
| D-14 | 元权限 §11 第 2–9 条各至少一条拒绝用例、一条放行用例;所有者豁免 | 接口测试 |
| D-15 | 改用户属性使自己的属性值变化 → `self_grant_forbidden` | 接口测试 |
| D-16 | 模型发布与每次运行前重判负责人授权,不满足报 `model_source_forbidden`;模型产出列敏感级按血缘取最高 | 接口测试(与《08》§7.3 共用) |
| D-17 | 授权、属性、列元数据的写入与 `policy_version` 加一在同一事务;改完下一个请求即生效(多实例) | 集成测试:两实例交替请求 |
| D-18 | 主程序权限版本变化后,数据基座在轮询间隔内生效;代表令牌 `av` 大于快照时先同步;快照陈旧超过上限时成员取数 503 `org_snapshot_stale`,应用不受影响 | 集成测试 + 主程序桩 |
| D-19 | 随本体可见:不受限、空集合、一般集合、超上限、主程序超时、离线任务(服务账号)六种情形的回应 | E-92 至 E-95 + 单测 |
| D-20 | 随本体可见的字段继承:主程序对用户隐藏的属性,镜像列在该授权内为隐藏 | 主程序桩 + 单测 |
| D-21 | 可见集合缓存按 `(租户, 用户, 对象, 匹配, authz_version)` 命中,60 秒后过期 | 时间桩 |
| D-22 | 行数截断:用户 LIMIT ≤ 上限时不改;> 上限或没写时改为上限 + 1;集合运算作用于整体;`ORDER BY` 结果顺序保持 | E-97、E-98 + V1 的 5 条 |
| D-23 | 各渠道超时、行数、字节生效;超时由专用游标上的计时器中断实现,返回 504 `query_timeout`;对父连接中断不算实现 | 集成测试(慢查询桩) |
| D-24 | 并发:租户实例内同时执行 ≤ 4、成员 ≤ 2,排队超时 429 `engine_busy` 带 `Retry-After`;实例缓存复用,不每查询新建 | 集成测试(计数实例创建次数) |
| D-25 | 错误脱敏(H10):任何错误响应里都不出现连接串、口令、本机路径、挂载别名、`__src`、`__cte_`、内网地址 | 对全部失败用例的响应体做正则扫描 + E-114 |
| D-26 | 引擎 `PermissionException` 映射为 500 并产生安全告警日志 | 故障注入 |
| D-27 | 访问审计字段齐全(含 `result_refs`);写审计失败时返回 503 `audit_unavailable` 且不返回结果 | 集成测试(审计写入故障注入) |
| D-28 | 访问审计表应用角色无 `UPDATE`/`DELETE` 权限 | 数据库权限检查脚本 |
| D-29 | 返回形状:脱敏列 `masked = true`、类型为 `VARCHAR`;`applied.summary` 不提隐藏列;`DECIMAL` 以字符串返回;请求编号只在响应头 | 接口测试 |
| D-30 | 一个引擎实例从不同时或先后承载两个租户 | 集成测试:双租户交替查询,断言实例归属 |
| D-31 | 必带过滤列:三种写法的判定符合 §20.1(E-112);跨源单侧超上限 422 `cross_source_too_large`(E-113) | 自动化测试 |
| D-32 | 权限体检对 §13 每个 `check` 都给出结论,前一步不过后面照样给;体检写操作审计 | 接口测试 |
| D-33 | 外部用户统一登录、代表令牌均 401;授权主体写 `external` 角色 422 `grant_invalid`(`external_subject`) | E-103 + 接口测试 |
| D-34 | 授权保存校验:§5.4 每个问题码至少一条用例,问题一次全部返回 | 接口测试 |
| D-35 | `result.<编号>`:只在智能体渠道、按(租户、提问人、回合)查找、30 分钟过期、深度 ≤ 5、权限按此刻、展开后的 CTE 在输出里只剩 `__cte_<n>` | E-115 至 E-120 |
| D-36 | sqlglot 与 DuckDB 版本在锁文件中固定;升级时 D-04、V1 全集、本附录与 V1 的报错侧信道回归用例先跑 | CI 检查 |
| D-37 | 指标编译写法:`FULL OUTER JOIN`、`FILTER`、`quantile_cont`、常量时间轴、`AT TIME ZONE`、`TIMESTAMP` 字面量放行;非常量时间轴、标量位置生成器、`timezone()` 拒绝 | E-121 至 E-127;《09》§4.6 的编译示例原样过网关 |
| D-38 | 功能点兼任:租户未授出 `df.metric.certify` / `df.ask.curate` 时,持 `df.metric.manage` 者可用并可授出;任一角色被授予后兼任失效 | 接口测试 |
