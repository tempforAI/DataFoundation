# 云端接续第 2 轮阶段一（施工候选，未验收）

## 父头与隔离

- DataFoundation #3 候选父头 `fae08e9470312f92cf1b874d7bb385d336f10214` 的 533 个 blob 从远端逐 SHA-1、大小、mode 复核后恢复；以独立云虚拟机、合成数据、真实锁定依赖施工。Ontology #16 首阶段 P0-07 候选 `c883b1be5dda3eb598dab391608c25480eac14cb`；原施工分支及 main 未修改。
- 不合并 main，不部署生产，不读写用户本机/存量库；所有合成 PG 实例停库。此记录不等于 00 评审通过，未验的包继续施工。

## 本阶段实物

- P1-06：配对、清单与封存凭证、组织快照原子发布、时区和版本核验、JWKS 持久化、可见集合客户端、租户级一次性 state/jti、安全的 SSO 与协议外壳；真实快照超过 15 分钟拒绝而不伪造已核时刻，停用撤会话并限制未知安装刷新、轮换/重置审计。业务 MCP 工具与动作实现以及真实两服务全链路尚须后包。
- P1-07：可信 SQL 工厂、受限官方扩展、独立 worker 目录、按租户和查询 ID 主动取消、并发准入与代际回收；见 [P1-07 本轮矩阵](P1-07-round2.md)。双架构官方扩展锁真实校验：amd64 DuckDB 2.0.1 + ducklake/postgres_scanner、合成 PostgreSQL 16.2 非超用户目录写入两行后只读重挂，聚合正确，实际目录 metadata version=1.1；arm64 的官方文件 SHA、ELF、版本和 commit 核验，未在 arm64 实机执行。不是全部源/湖挂载性能与容器验收。
- P1-11：严格 PostgreSQL/MySQL/SQL Server 类型规格、凭证 tenant/source/version AAD 封存、DNS 全解析判定及 pin、有界只读 DB 探活/元数据、内部主库指纹拦截、租户仓储及 CAS；见 [P1-11 本轮矩阵](P1-11-round2.md)。实际 PG16 合成源和元库；MySQL/PG12/TLS/SQL Server 完整真源与生产 CRUD 授权启用编排未验，后续独立施工。
- P1-19：正式 Dockerfile 与独立 Compose/override、数据与外呼边界、init-env/PG init、扩展锁、最小 admin init/migrate/status/health。双服务同宿主 HTTPS 端口碰撞经真 Compose 发现后独立缺省 8780/8743；ACME 标准端口、外部入口转发假设见 14/16。Docker CLI 28.3.3 / Compose 2.39.4 官方校验后运行真实 config（没有 Docker daemon，未运行容器）。后续备份恢复、联合和运维演练继续施工。

## 本阶段独立整合与复验

- 原完整仓非实库闸门最终：690 passed、0 failed、0 skipped，158 live deselected，22 subtests；安全非 live 119 passed、0 failed/skip，11 subtests。全仓覆盖门槛（不是混入实库覆盖）：bridge 1496/1652=90.56%，connect 557/588=94.73%，engine 786/865=90.87%；Ruff 格式/检查、项目 mypy 241 个源码、架构守卫通过。
- 上一整合版本实库（其后仅补锁 metadata、connect 非 live 测试和 admin 时钟/精确入口断言）：真实合成 PG 16.2 + pgvector 0.8.2 UTF8，137 passed、0 failed/skip；PG16/stub 夹具另 2 passed、16 deselected。包含租户、配对/JWKS/SSO、审计、维护、store、admin CLI、engine 官方扩展和 connect 真实探活等。未验 PG12、MySQL、SQL Server 容器与全部 fixtures/live。
- 环境配置 91 变量、6 真 Compose 组合；版本锁 41 Python 锁包、342 npm 锁包、5 个官方扩展和真实 DuckLake 目录 1.1；D1–D7 正式组合静态与 D8 主程序 5 × 本仓 4 个真 Compose 配置对比通过。未做容器级网络负探测/双服务启动停止/CPU 限额演练。前端原锁 lint/typecheck/build/API 检查通过，Vitest 12/12。
- 另一独立合成真 PG + mount-only 私有路径执行原 startup.boot，实际 app Uvicorn 回环入口 healthz 200、readyz 200（database/migrations/master_key/data_dirs/extensions 均 ok，paired=false）、未登录 me 401；非 Docker，未对 0.0.0.0 正式入口绑定。没有 ZenS 外呼。没有 daemon 不冒充仓库全 gate 或真实 Docker 部署。
- 真实红绿：初装扩展锁因 mysql_scanner 官方静态 LGPL 依赖被原许可闸拒；如实登记许可待批，开发门槛通过，**发布许可仍拒绝 3 项（mysql_scanner、pymssql、certifi）**，不可标成已批。初整合 connect 非 live 488/588=82.99% 未过，增加真实合同单测/故障注入后 557/588。init admin 直接时钟红与既有入口测试红修为 SYSTEM_CLOCK 和明确第三入口；DuckLake format 缺版本元数据前先实库验证 1.1 再补锁。未放宽任何原门槛。

## 后续与真实阻断

P1-06、P1-07、P1-11、P1-19 均为进行中，不标整包完成。P0 工作链、P1-08/09、源启用 CRUD、备份/恢复、协议双服务、后续 2–4 期仍继续。K-01 真实存量迁移策略和许可审批未决；不可绕过正式发版许可，不触生产。浏览器 E2E、完整 Docker runtime 和发布验收未执行。

R5 对照：Ontology 父头所有 R5 支持的源码后缀均已精确恢复，并叠远端 P0-07 审查修复，独立 Git 索引（内容检验，不冒称真实 Git 历史）；与本候选 R5 复制守卫通过，0 命中。文档守卫自测 6 项通过。

文档实检：预装 Chromium 无法启动；独立云工具链固定 Mermaid CLI 11.12.0 + headless Chromium 131 实际渲染，变更 6 份文档/5 图块全部通过，未改产品锁或文档原图。
