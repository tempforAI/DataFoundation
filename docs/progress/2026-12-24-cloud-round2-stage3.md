# 云端接续第 2 轮阶段三（继续施工）

父头 DataFoundation #3 `84d13be00422fb04e8f4b0be48ce0b789bf157eb`，Ontology #16 已发布父阶段 `271c9d4b148aff2efe84ac51d77772bf45a043d5`。本轮只在云端隔离虚拟机、合成数据、各仓继续草稿施工分支，不修改原施工分支/main，不触碰生产。仍是施工中，不是整期验收或发布。

## 本候选新增

- P1-08 有界、版本及新鲜度绑定的权限与可见集合缓存；每次访问仍核对真实 tenant/member/installation/scope/authz。事务权限读取不使用跨请求缓存；模型 owner、列敏感级与血缘保护的安全基础。原 policy 路由按职责拆分（619/100/147 行），注册及 OpenAPI 形状保留。
- P1-10 对真实锁定 DuckDB 执行路径、named params、只读可信临时关系、限行/字节/并发、独立 cursor 超时与主动取消、同事务访问审计。真实 P112 multipart upload → 显式确认 → 实际 queue/worker → 不可变租户 Parquet → 可信文件 publisher → P108 权限行/列裁剪与 mask → SQL 查询与审计闭环。物理路径及文件指纹复核，拒目录越界、symlink 和同版本原地替换；非授权 PostgreSQL/MySQL/SQLServer/湖仓 attach 仍拒。精确结果列遮罩/歧义保守血缘；原生查询返回后最终事务重查 session/feature/版本，真实 logout 并发不返撤权后的数据、审计拒绝零行字节。审计当前记录已暴露列集合（非最终精确引用列口径）；未完成生产流式导出/其它源挂载/全套血缘与系统全量扫描。
- P1-12 锁定 HTTPS transport 的真 TLS/SNI/Host/证书/大小/压缩边界，HTTP schema/凭证/AAD/分页/重试的验证层；固定三项依赖官方 hash（python-multipart 0.0.37，charset-normalizer 3.5.3，defusedxml 0.7.1），不改变旧依赖版本。真实 CSV/XLSX 解析到 Parquet、完整档1上传/预览/确认/worker、RLS/额度/跨租户拒绝；source 注册、真实 probe、sealed credential 版本、shape/flatten/cast 内部能力。未完成完整 HTTP gateway、SQL Server/其它真实源、档2、全 UI 及恢复运维。
- 统一 PAGE_ROUTERS 导出与应用注册：原 me、policy、文件、queries；真实 Web schema/TS 按当前 Python 导出重新生成，不手改。

## 原闸门与实测

- 原静态 Ruff lint/format、Mypy 全341源文件、手写175文件/716 tracked（文档登记前）800行/1MiB守卫通过。原全仓 non-live **1102 passed/0 failed/0 skipped、22 subtests**；security 286/0/0 +11 subtests。原覆盖阈值未放宽：bridge 1549/1704=90.90%，connect 2840/2944=96.47%，gateway 1070/1138=94.02%，policy 1630/1711=95.27%，engine 977/1073=91.05%（报告项）；全部覆盖门槛通过。Web lint/type/prod build/API exact、Vitest 4 文件 12/12 通过。
- 版本 V4 实装44包与 dev lock 相同，V5 342 前端锁，V6 5扩展；真 Docker CLI 与 Compose config 环境6组合、D8 5×4 两仓静态组合通过（不是 Docker daemon 实际容器运行）。R1–R5、合同中立性、manifest/validate/compat/export 自测通过；R5 对当前真实主程序组件组合源码，无复制命中。开发许可111通过/3待批，release gate **拒绝** certifi、pymssql、mysql_scanner，不降低许可条件。
- 真实合成独立 PG16.2 + pgvector 0.8.2 UTF8、原生锁定 DuckDB/Excel 等完整适用目录 **155 passed/0 failed/0 skipped/0 errors**；PG16 meta/source 真冒烟2/0（另3未验）、PG16/stub fixtures 2/0（另16未验）、真实 TLS transport 1/0（另2非 live 未选），独立 PG 正常停止。包括真实备份恢复、tenant/RLS/审计、源生命周期/文件/权限、真实 SQL 返回后 session 撤权拒绝。前一轮同范围真实结果 146 passed/6 failures/3 errors：实际 traceback 显示 runner 缺 PATH 内 pg_dump 与错误指定扩展子目录，非擅改断言；保留首次红，修正原生 PG16 工具 PATH、以候选精确 lock 和验证过 amd64 二进制的完整目录重新跑全部，最终上述零失败。PG12、MySQL、SQL Server、ARM64 执行及真正 Docker 容器运行仍未验证。

## 两仓继续进度与剩余

Ontology 之前真实 SSO/组织与 ACL 撤权、真实 Chromium 菜单跨仓已验（非锁版本完整浏览器）。当前 P0-10 upsert、P0-11 回合目录/预算、P0-12 动作确认/可恢复 worker/撤销锁序、P0-16 实际工具管理 UI 的候选仍在全量组合检查；原真实签名 MCP 只读工具调用及回合留痕已以真实 Go HTTP/PG/Ed25519 跑通。不得把独立候选的 test 或浏览器测试作为全量候选的通过结论。Ontology 当前已发布父阶段的 CI run 失败、Docker E2E skipped；可访问步骤为空、日志 blob 404，原因未证。DataFoundation 当前已发布父阶段无 pull_request run。未声明正式 CI 绿色。

P1-13 写入/动作的真实领域、PG/TCP 与原 callback/worker 仍独立组合；P1-14 master-sync 的数据完整性、checkpoint/RLS、密封 identity 与实际批量 sender 组件待安全 system reader，不绕上限或启用可能误重建已删除记录的 mark；P1-15 等后续继续。真实跨仓 signed action 端到端、双 App 完整 Docker 隔离、正式发布许可证/K-01、全部施工包尚未验收，保持“进行中”。
