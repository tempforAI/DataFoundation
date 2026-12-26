# 云端接续第 2 轮阶段二（继续施工，不是整期验收）

父头：DataFoundation #3 `4b6d6e81717b6a3cb62447329944a38541f8c8bb`。本阶段精确叠加已验证的 P1-06 wire 修复、P1-08 权限核心及真实 API、P1-09 网关、P1-11 生命周期/发现、P1-19 备份恢复。原施工分支/main 不变；没有真实生产数据或本机操作。

## 跨仓真实进展

- Ontology #16 依次实际提交 P0-08 `8e8c3b5d53edde009062518aa0a400bdd8009b73`，锁次序优化 `a04a2471b4de733b1129307120abbc173894feb7`，P0-09 + P0-10 读接口与模板 `95af4c405641c84b1e8c5433f163e6594e3f5988`，P0-11 目录与熔断 `52b76c3b29a554dc418071b75af0afb020ab1780`，P0-15 菜单 `271c9d4b148aff2efe84ac51d77772bf45a043d5`。草稿保持开放、不合并。
- P0-08 完整云端原 Go 模块 UTF8 真实 PG：1263 通过 / 0 失败 / 2 个原可选性能开关未启用；原 p95 阈值未降低。死锁用真实 PG 旧候选 SQLSTATE 40P01 复现，改 client→installation 锁序后 4/4。前端 1151 通过。
- P0-09 原登录 auth_time 的前向迁移 0008、P0-10 只读/可见集合，真实两端服务各自独立的 PG16.2 + pgvector、真实 HTTP 完成配对一次性、签发/JWKS、授权码/PKCE、回调错误/重放拒绝、轮换、真实组织/版本/权限。初 wire 红（角色 external 元数据、部门 code nullable）按合同修复 DF 镜像，不能绑定外部成员；真实取消角色后旧凭证权限不扩大、停用成员后旧会话和代表凭证拒绝。使用真实本机云端 headless Chromium 131、Playwright 驱动完成浏览器 OAuth；非正式浏览器锁版本，未跑完整原锁 E2E。Go 合并完整 suite 单独进行中，不将前一轮 full gate 冒称本轮全过。
- P0-11 实际签名的 MCP initialize/list、租户隔离、目录失败保留、单飞与失效复核、真实进程熔断/限额；生产装配 detail/refresh/changed 的真实 PG HTTP race 5 组、304 路由拒绝矩阵 236 及 304+3 NUL 全通过，原架构守卫、真实 TS 生成、静态 build/vet。回合预算/工具执行仍施工，不标全包。
- P0-15 实际 Go 生产 runtime 与 DF 独立两服务浏览器跨仓三组：显式配置外部应用菜单、原菜单不变、安全 manifest URL、新 tab 的 opener 空且 DF 无 Referer、真实 OAuth 登录、安装停用后隐藏且原引用留存。未把测试替身当生产 circuit。完整 browser/Compose 验收仍未做。

## DataFoundation 本候选实测

- P1-08：真实 RLS snapshot、行列授权、同事务权限变更与 CAS/审计、ABAC 属性、可信已发布本体 identity、原数据遮罩、管理/体检真实 API、真实 bridge visible-set 依签名当前 tenant/member/install/scope/version failclosed；过期/旧版本/外部成员不得授权。有限缓存与 model owner 安全额外增量在开发中（未纳入此候选）。
- P1-09：锁 sqlglot 30.40.0、DuckDB 2.0.1；只读单语句/严格函数和表白名单、可信关系替换、行策略/遮罩 AST、named 参数、可见集合临时关系、最终解析和安全检查；P1-10 执行/接口/审计另包。
- P1-11：源 CRUD 真实权限与事务审计、凭证 AAD/CAS、启用必须最新成功探活、变更代际和 job 入队、源发现工作器真实合成 PG；复杂依赖的停用/删除按合同保守拒，整体生产 worker 装配与其它真源继续。P1-12 的 HTTP/文件连接器作为独立候选继续组合全门槛，本提交没有夹入它。
- P1-19：实际合成 PG16.2 备份恢复、认证 archive、防篡改/错主钥匙拒、保留非 DF schema/迁移、单事务恢复、独立新目标、audit verify、backup retention/prune 默认 dry-run、显式确认、保护手工/升级/迁移档和最后一份；联合 checkout/image-tag Compose 真实 config。没有 Docker daemon，不冒称实际容器运行、自动计划或异地备份。
- 独立现候选原全仓：**955 non-live 通过、0失败/skip、171 live deselected、22 subtests**；security non-live 222/0/0 +11 subtests。覆盖门槛全部通过：bridge 1533/1685=90.98%，connect 932/981=95.01%，gateway 481/513=93.76%，policy 1455/1535=94.79%，engine 786/865=90.87%（只报告，不作为跨包替代）。静态 Ruff/Mypy 286源文件零错误。
- 真合成 PG 16.2/vector UTF8 **150 live 通过、0失败/skip**（包含真实权限管理/组织撤权、备份恢复、审计、连接器/发现/引擎/原模块），fixture PG16/stub 2/0，16 deselected；停库。未验 PG12/MySQL/SQLServer 实容器及全部 fixture。
- 版本锁、环境91变量/6组合、独立Compose D1-D8、R1–R4、协议中立性、开发许可证真实通过；发版许可仍有三项待批不得发布。源文件守卫实红：手写 rewrite.py 1001行按职责拆为 531/490 行，真实测试不减少；生成 API .d.ts 误判按 00 原规则精确修正生成路径（任何文件1MiB仍检查、手写.d.ts自测仍拒），真实生成物不是手写。手写147文件、总657文件通过。
- 首次包含 P1-12 的大组合非live 860/0、真PG149/0，但 connect 83.20%低于原90%，不发布该组合。独立 P1-12 后续新增真实单元测试及需锁hash三依赖，在完整组合里重新核验之后才进入候选，不能拿实库覆盖替代非live。此候选未放宽任何安全覆盖门槛。

## 待继续

P0-10 批量 upsert 已独立真 PG 测试但尚未入远端组合；P0-11 turn snapshot/工具执行、P0-12 动作、P0-16 界面、P0-17 全联调，P1-10 执行、P1-12 完整连接器、P1-13/14 等继续。所有上述包状态“进行中”，没有标“已完成”。源/湖完整实际挂载、正式 Docker 双仓隔离运行、发布许可/K-01 明确待决、期二至四按真实依赖持续施工。

阶段二收尾补证：Ontology P09/P10 读接口+错误模板原完整 Go suite 在独立 PG 实际结束 **1281 通过/1 失败/2 性能开关 skip**，唯一原 `TestPerfListWithDeptTreeScope` p95 71.626 ms 超门限 68.814 ms（35.3%），保留失败，正在单项独立复测、不修改原阈值、不拼成全 suite 绿色。该失败不是其它真实 HTTP/跨仓用例的跳过。P0-15 完整前端 87 文件/1166 测试通过，无失败或跳过；真实 PG race 与浏览器菜单三组证据已验。

本候选网页真实 lint/type/build/API（重新生成）与 12/12 测试通过；R5 与上述真实主程序全部支持源码比较 0 命中；实际变更 8 份文档、4 个 Mermaid 图块均经渲染通过。P1-12 隔离子候选后续非live 覆盖已有 1572/1620=97.04% 行，尚须叠加其三依赖及新安全层在全仓重跑，不写成该候选已通过。

原性能失败独立单项复测（全新真实UTF8 PG，同一候选、原阈值）：dept_tree p95 45.207 ms、无范围 43.134 ms，增幅 4.8% ≤ 30%，PASS，PG 已停。首次全套失败与单项复测分开保留，不冒称一遍全套绿色。
