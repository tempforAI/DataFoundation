# 云端接续第 2 轮阶段四（仍在施工）

父头 DataFoundation #3 `203a8f968be362640ebe39e6d572d0116fc6fcd8`，Ontology #16 已实际推进至 `6785579e5136a1cb33d8cdef21cd558645a04f03`。均继续独立草稿，原施工分支和 main 不动。测试只有云端隔离虚拟机、合成 PG/HTTP/数据。

## 已纳入的组件

- P1-13：动作定义与作者只预演、强制试演后启用、明确不可撤回确认，与好权限/当前配置版本/RLS/密封凭证同事务审计。实际 HTTP（合成上游 TCP）和单语句原生合成 PG 写入：预演不写、confirm 只排队、实际 lease worker 一次执行、重放不再写、未知状态不重发。实际已配对 loader 建立原有 signed callback（Ed25519 / JWKS / JTI / ref / 当前 scope 检查），原默认 jobs registry 实际装配 action worker；未配对无回调；页面 API 与已有 PAGE_ROUTERS 统一注册，真实 OpenAPI/TS 再生，cookie+CSRF、越租户拒、旧版本拒、试聊不可执行、停用/撤配拒。完整主程序→DF→上游的双服务组合仍正在联调，未把独立组件的真实签名测试叫全 E2E。
- P1-14：真实前向增量迁移 0012_master_sync_identity（旧 0001–0011 SQL 不改），密封 identity 材料/AAD、snapshot digest、恢复 checkpoint。同事务 RLS、批量映射/校验、真实合成 2345 条/3 批后恢复/最后 2 批/不重创，失新授权及时拒、每批重验 owner/source/policy，已成功批可查。真实 extension upsert HTTP sender 边界；worker/reader 仍为组合测试的合成 DI，缺安全受控系统 fullscan，生产不注册该路由/worker。不启用可能在目标删除后误创建新记录的 mark；旧缺 sealed identity 的同步项拒，原生产迁移/K-01 不触碰。期四原预留序号顺延，DDL 文档逐对应并实际 Mermaid 检查。
- P1-10：CSV 导出安全基础、worker 独立 native cursor/writer、同租户一次 token hash、公式前缀中和、行/字节预算、流式导出20,001真实行超出控制台上限，RLS/授权/审计/queue/lease、精确列审计、撤 export grant 后无 artifact；真实原 file upload→Parquet→授权→queue→CSV→一次 download repository。尚未生产挂导出路由及 register_export，因为 worker 共用内存预算和取消不早退、24h 文件/30d 行清理、XLSX 等仍要实证。导出实际归入 gateway 子包，保持 02 §5 原16个顶层包，不改守卫。

## 本候选原门槛

- 真实完整 non-live **1317 passed / 0 failed / 0 skipped**，22 subtests；security 318/0/0 +11 subtests。原安全覆盖阈值不变：actions1230/1312=93.75%，bridge1644/1808=90.93%，connect4455/4705=94.69%，gateway1561/1654=94.38%，policy1630/1711=95.27%，engine977/1073=91.05%（只报告）。静态 Ruff/strict mypy406源文件通过，手写200文件/784 tracked（文档登记前）800行/1MiB门通过。真实 Web lint/type/build/API exact、4文件12/12测试通过。
- 真实 PG16.2/vector UTF8 合成独立环境全适用 live **171/0/0/0**，PG16 meta/source smoke2/0、PG16/stub fixtures2/0（未选16）、真实 TLS1/0，库正常停止。前置真实失败证据保留：新增 exports 顶层包与原16包守卫冲突、同名测试模块收集冲突、最新主体 fixture 自动创建占位 pairing 令测试再次 INSERT id=1 触发 SQLSTATE23505。修复是真实迁入 gateway（不改16包断言）、明确测试包边界（不跳过）、合成真正 pairing/secret/JWKS 在 tenant fixture 之前写入（不改产品和断言）。重新运行完整上述门得零失败。
- 旧 11 个迁移原字节不改。新迁移与文档标准检查7份、15个 Mermaid 图块实际渲染全部通过。不是正式生产 or Docker 升级测试。
- 正式容器 daemon 不可用；真实 Docker CLI/Compose config 环境六组合、D8 两仓 5×4 静态组合、R1–R5 分离（对当前真实 Ontology 读工具候选源码）、V4/V5/V6 版本锁、合同 manifest/validate/compat/export、中立性均过。开发许可证111通过/3仍待批，release 拒 certifi、pymssql、mysql_scanner，不宣称可发布。

## 主程序及下一步

- Ontology `524adbe62e0ca01c9cf6347629abffd795313f77` 真实独立 UTF8 全 Go 1330/0/2 原可选性能 skip、24 PG 定向与8官方指纹通过；`6785579e5136a1cb33d8cdef21cd558645a04f03` 则新增实际 signed read MCP、目录收益与可选 trace，24真PG及3race、8官方指纹/build/vet通过。实际外部动作 preview→待确认→真正签名 callback 候选已经实际 PG 与 race 单独通过，仍待最后组合和双服务联调；P0-16 最终 UI 按真实生成DTO验证。不会以父套件替代新增完整套件。
- P1-15 五个工具、P110 signed agent caller、P112 API after-read ACL 的独立合成组件正在组合，未在此提交中宣称挂全部工具。实际 API native projection 总内存预算和取消保槽要实证后才启用。正式双仓 Docker E2E、全部施工包、发布条件继续未完成。
