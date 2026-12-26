# 2026-12-24 云端续调与组合候选记录

> 本记录仅反映云端隔离候选的施工与可复验结果，不是完成提交、发布、正式闸门或用户验收。未合并 main，未接触生产库或用户电脑。

## 基线和环境

- DataFoundation 施工 PR #1 父头：`51c9b33173d0b7faa87e529e90433d01ce37edba`；已包含 PR #2。主程序 Ontology PR #15 关联父头：`d3b611d0a27b6b9ddc9219e8968d416b2386be6c`。
- 独立候选草稿：[DataFoundation #3](https://github.com/tempforAI/DataFoundation/pull/3)（[候选分支](https://github.com/tempforAI/DataFoundation/tree/codex/cloud-continue-20261224)）、[Ontology #16](https://github.com/tempforAI/Ontology/pull/16)（[候选分支](https://github.com/tempforAI/Ontology/tree/codex/cloud-continue-20261224)），均 open/draft 并指向各自原施工分支；原 PR #1、#15 未改，未合并 main。
- 源文件按精确远端提交树与 Git blob 摘要恢复，DataFoundation 核验 506/510、0 损坏；未取三张非门槛业务说明 PNG 及 `research/poc/v3-perf/results/federation.json`。这是独立源快照及合成索引，不是拥有原分支、标签和真实 Git 历史的 checkout。
- 云端工具：Go 1.24.0、Python 3.12.16、pytest 9.2.0、mypy 2.5.0、Ruff 0.17.7；Python 41 个开发锁定依赖，DuckDB 2.0.1、sqlglot 30.40.0；Node 24.24.0/npm 11.21.3，使用前端锁安装 317 个包。真实 PostgreSQL 16.2 和 pgvector 0.8.2 从官方源码编译，扩展创建验证通过；独立合成数据、回环连接，测试结束停止。没有 Docker，不能假装五个隔离 Compose 容器。

## 施工子集

- 主程序 P0-05（03 §16 WP2）：纯计算加密和种子 AAD、EdDSA 签发与验签、四类 typ / 八种用途、服务级 JWKS；保留旧 HS256 与模型密文。HTTP OAuth/JWKS 路由属 P0-09。本轮仅施工子集。
- 主程序 P0-07（03 §16 WP4）：authz Extension(scope)/ExtClient() 规格、11 项 scope/enums、服务身份隔离和默认拒绝，没有挂新增 middleware 或路由。本轮仅施工子集。
- 现有父头已有 P0-04 基线 SQL、P0-14 fake 模型外部工具相关代码，而施工总表记录滞后；P0-04 已执行真实库 17 项基线回归，另有指纹工具 16 项测试通过；P0-14 已在精确主程序 agent 源上完成聚焦 108 项与全部 agent 816 项测试，0 失败、0 跳过；未验证 Go 回调、Compose 或浏览器联调。保留原状态，不能据代码存在或局部回归判定完成。
- DataFoundation P1-06、P1-07：分别见 [P1-06](P1-06.md)、[P1-07](P1-07.md)。均为进行中；有效配对后 SSO 接入实际启动装配，未配对不挂接，其他生产扩展协议接口未装配完，不开放尚未实现的路由。
- DataFoundation 原有审计、维护补正：校验 SQL 失败通过事务保存点回滚后持久化错误回执；迟锚定的旧操作日志行和访问月分区在锚定校验窗口及既有宽限结束前不清除，保留正常未锚定旧日志的既有清理政策；维护表锁 NOWAIT，遇并发冲突通过现有错误路径重试。平台维护每次新建管理员事务必须提供运行库，并在任何删行/分区 DDL 前通过双随机事务咨询锁对实际目标库复核，错库拒绝。未重写已发布锚摘要；生产审计吞吐、维护锁影响、保留延迟仍待实测与评审。

## 红绿与组合证据

- 原审计/维护代码配新回归：3 失败，补正后相关两个测试文件 11 通过；错库维护的两个新回归在修补前 2 失败，之后 audit/jobs/store 真实 PG 回归 90 通过，全部 0 跳过。错指另一实际 DF 库及模拟主程序特征库均拒绝，目标库记录与分区未改。
- 主程序 agent：精确父头恢复 91 个源 blob 与 2 个真实 fixture，原锁定 Python 3.12.16 环境 23 个包，pip check、86 文件 Ruff lint/format 通过；P0-14 聚焦 108/0/0，全部 agent pytest 816/0/0。此非 Go 回调、Compose 或浏览器联调。
- 主程序：早期 Go race 三包、vet 与架构守卫 6/6；后续真实完整 backend build/vet 通过（保留原 Go module，构建仅禁 VCS stamp），六包 race、全架构守卫 22/22、workflow 两包通过。P0-04 真库基线回归 17 项、fingerprint 工具 16 项通过。真实 PG16.2 的 key store 3 通过、0 失败、0 跳过：空 JWKS/未配对拒绝无写、配对事务回滚/提交及缓存失效、8 个并行实例保持一把钥匙、手动轮换/跨实例刷新限流、改密恢复轮换、24 小时退休、插入失败回滚；真实 authz 26/26。
- 主程序首次全量 Go 回归：817 用例通过、6 失败、1 跳过；54 包通过、2 包失败、22 包无测试，因 panic 未完整跑完，不能计作全量通过。其中深层 JSON NUL 检查失败在精确、未叠加任何补丁的原父头亦能复现；已单独作最小深度边界修补并执行回归实测，该独立修补不归 P0-05/P0-07/P1-06/P1-07。另发现首次合成 PG 采用 SQL_ASCII，导致中文/全文检索一类测试环境问题，已核实并改用独立 UTF8 合成库重新运行；保留原失败记录，没有通过篡改源码掩盖环境问题。首次完整 UTF8 重跑为 1236 通过、1 失败、2 跳过，失败因源快照缺少原 `tests/kb-eval` 两个 fixture；按精确父头补齐两 blob 后单独 KBEvalRetrieval 1 通过，最终全套亦通过。保留首次 SQL_ASCII、NUL 与缺件测试的原失败记录，不把缺件或未运行当作通过。独立 NUL 修补已叠入 Ontology 18 文件候选，18/18 最终文件的本地 SHA256、Git blob、长度和原基线逐项核验吻合。
- 最终 Ontology 后端候选核验 1530 文件（1521 基线中 1512 不变、9 修改，另 9 新增），0 mismatch、0 extra。最终 18 文件候选完整 backend build/vet、core 及六包 race、workflow 均通过。真实 PostgreSQL 16.2/pgvector 0.8.2、UTF8/en_US.utf8 环境下 `go test` 全量 1237 通过、0 失败、2 性能开关未启用而跳过；56 个有测试的包通过、22 个包无测试文件。真实 ITest 子集 477 通过、0 失败、2 跳过（已包含在全量中，不相加）。跳过项是 TestPerfBaselineImportAndList（需 ZENS_PERF=1）和 TestKBPerfSearch5000（需 ZENS_KB_PERF=1），未声明其性能验收通过。PG 正常停止。
- Ontology 候选在草稿分支持久化三个逻辑提交 `28bb5c3`、`5a5f3ef`、`0b176af`；远端完整树 1949/1949 逐项核验吻合，原 PR #15 不变。
- 两仓实际协议层：同一云端命令由 Go 签发器/JWKS 输出经管道到 DF 实际 TokenVerifier；不打印或落盘测试令牌/钥匙。catalog/tool/action/cancel/identity/SSO/service-account 七正例，九负例覆盖错 aud、签名篡改、错 execute/cancel ref、action/cancel 重放、错 nonce、SSO 冒充动作等，共 16/16 通过；租户上下文绑定由 DF 自身测试验证，不计入本次跨语言联测。未复制对方产品代码，非完整 HTTP、浏览器或用户会话端到端。
- 主程序不依赖 DF 的原生核心烟测：最终 18 文件候选，独立 PG16.2 UTF8/en_US.utf8/vector0.8.2 完成真 7 个迁移；仅回环的 backend 与 agent fake 启动，两服务 health 及 meta 返回 200、三个真实前端入口及 JS 返回 200 且字节匹配。未认证 me 401，合成注册 200，错密码 401，正确登录 200，me/packs/巡检维保安装/agents 200，会话创建 201，真实 backend → agent fake 回答 200 且 answered 和规则桩提示，读取持久会话 200。合成库只有 1 tenant、1 会话、2 消息，ext_clients=0、ext_installations=0；无 DF 进程、无扩展登记。三服务均在退出时停止，初始 Unix socket EPERM 与预检错误亦各自清理。此是原生进程/真实请求烟测，不是 Compose、浏览器 E2E 或生产验证。
- 默认未配对生产应用装配的本地 ASGI 独立探测：三条 `/sso/*` 及 `/zens/v1/health`、MCP、执行/取消共七条入口均拒绝且未访问数据库；有效配对时实际加载与挂接 SSO 的真 PG/ASGI 另有用例验证，未完成的扩展协议路由保持拒绝。DF 实际 app factory 原生 HTTP 独立探测：/healthz 200、/readyz 503（部署扩展缺失）、未登录 /api/v1/me 401，未将 503 伪报为就绪。

- 最新代码组合（审计与管理员库身份补正、P1-06 最终增量、P1-07 第四轮）：相对精确基线 498 个原始 blob 未改、8 个原始文件修改、18 个文件新增，524 个已跟踪源码/文档；四个非门槛文件仍是明确省略项，无其他意外差异。该统计为本地代码组合，不含本次进度文档变更。DF 26 个代码文件已在草稿分支 `codex/cloud-continue-20261224` 持久化为三个逻辑提交 `4f57500`、`4fb5250`、`3dd2655`，远端完整树 528/528 逐项核验吻合（包括本地快照明确省略的四个原文件）；这不等于工作包完成、合并 main 或发布。
- Ruff 格式与 lint（212 个检查文件）、项目 mypy（196 个源码文件）、bridge/engine 严格 mypy（14 个文件）、架构守卫 42/42、R1–R4 通过；R1–R5 夹具自测通过（14 个 R1–R4 植入及 R5 复制/不泄露原文/干净样本），部署分离自测 26 项；环境、版本锁、许可证（104 通过、2 例外待批、0 拒绝）、文件体量及中立性检查通过。
- 最新非 live：582 通过、0 失败、0 跳过，22 子用例，143 live 用例按定向执行策略排除，不当作通过。中间组合曾因 bridge 行覆盖 473/548（86.31%）低于 90% 失败，补回归后最新全仓覆盖率门槛通过：bridge 616/651（94.62%），engine 515/562（91.64%，报告项）。
- 真实双仓 R5：原头所有符合扫描后缀文件逐条 Git blob SHA1、字节数、mode 核验，Ontology 1476/1476、DataFoundation 247/247，0 缺、0 损坏；独立合成 Git 索引仅用于枚举。对原头和叠加 DF 26 文件 / Ontology 16 文件候选分别执行原仓 `scripts/check_separation.py copy` 检查（`--zens-dir` 指向经核验的主程序源、`--json` 输出），两次均 rc=0、0 findings。其后独立 NUL 深度边界修补两文件叠入，最终 DF 26 / Ontology 18 文件候选同样真实 R5 rc=0、0 findings。三次均为真实源扫描，不是自测样本。
- 协议工具：validate 自测 9/9、manifest 0 问题、compat 自测 16/16，精确父头样例与当前候选对照 0 不兼容、相邻 MINOR 0 问题，中立性自测 5/5、文档自测 6 项。
- 最新真实 PG16.2/pgvector0.8.2 定向 `tests/live/audit`、jobs、store、tenancy、api、stubs、drill 与元库/PG16 源库烟测：122 通过、0 失败、0 跳过（含最终 paired SSO 用例）；PG16/stub 数据装载 5 通过、0 失败、0 跳过（6 条 MySQL/MSSQL 用例明确未执行）。安全子集 `pytest -m security`：70 通过、0 失败、0 跳过，11 子用例。独立合成 PG 正常停止。各测试集合有重叠，不相加作为独立总数。
- DF 前端 lint、类型检查、构建、接口类型一致检查均通过；Vitest 12/12。构建提示 501.15 kB 压缩前产物超过 500 kB 阈值，尚非失败。以上最终可执行检查项 23 项皆返回 0，仅代表列明的检查范围，不是完整正式闸门。

- Ontology 前端精确客户端源 683/683（0 缺、0 损坏），原锁定 445 包；lint 及架构检查 45 项、typecheck、三个入口生产构建全部 rc=0；Vitest 85 个文件、1150 项测试全部通过，0 失败、0 跳过（391.82 秒）；miniapp 独立 115/115，check-miniapp 21 项通过。未跑浏览器 E2E 或 Docker Compose。
- 远端 CI 与云端独立测试分开记录：Ontology 新 [Actions run 51641427712](https://github.com/tempforAI/Ontology/actions/runs/51641427712) 为 failure，5 job fail、Docker E2E skip；返回步骤为空，Go 日志 404 BlobNotFound，未能证明 runner 实际执行情况或失败原因。12/16 旧评论的计费额度问题不能推断当前原因。DF 新代码 head 未见 workflow runs；未手工重跑 Actions 或修改账单。本次独立云端执行证据不等于远端 CI 通过。

## 未通过或尚未验证的边界

- 正式全闸门 `DF_GATE_LIVE=all scripts/gate.sh commit` 未完整运行：当前环境没有 Docker，真实部署分离检查已因 Docker 缺失退出 2，真实五组编排、D1–D7/D8、Go 容器/完整 CI、PG12、MySQL 8.4、SQL Server 2022、正式 gitleaks 历史扫描、Playwright 浏览器端到端均未验证。PG16 源库样例用同一合成 PG16 实例中的独立源库，不能冒充独立容器。密钥正则兜底不是正式扫描，既有测试/研究样例存在命中，不能报全通过。
- R1–R4 对本轮核验源快照实际检查；R5 既有合成夹具自测，也有上述全扫描后缀真实源原头与两版候选对照，三次均零发现。D8 仍未运行真实部署编排，需 Docker。
- 许可证扫描有两项例外待批；发版审批、数据保留及生产迁移资产确认仍未进行。K-01 存量部署有无数据必须由负责人确认；不得按无存量的默认假设直接重建。
- P0-08/P0-09/P0-10 等主程序后续包、P1-08/P1-09/P1-10 等网关与权限后续包、P1-19 部署、P1-20 对真主程序完整联测和期一闸门仍待施工与验收；未声明整个工作包或阶段完成。

