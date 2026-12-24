# P1-07 续调记录（二）

基线：DataFoundation `fae08e9470312f92cf1b874d7bb385d336f10214`（#3）。
状态：进行中，未作整包验收。实际云端 DuckDB 2.0.1，合成数据，锁定依赖。

## 验收矩阵

| 要点 | 已有实际证据 | 尚未完成 |
|---|---|---|
| 08 S-01 / 16 SEP-2.2 | 唯一生产工厂、锁定设置、五个正式扩展的实际 SHA-256/版本/绝对路径 LOAD，测试专用 EngineProbe 调用实际工厂 | 审计记录接入、正式镜像只读扩展目录验证 |
| 08 S-02 / 15 V-02 | 本机任意文件、他租户、穿越、替换 symlink、外部 COPY、ATTACH、INSTALL/LOAD、配置、远程文件读取拒绝；实际 httpfs；持久密钥设置禁用 | 湖仓挂载后完整旁路验证 |
| 08 S-03 | 档 1 snapshot 目录权限只读时 COPY 失败；worker 真实任务目录可用 | 正式 Compose 只读卷、DuckLake READ_ONLY、OS 容器验收 |
| 08 S-04 | 锁后外部 ATTACH、LOAD 禁止；正式扩展锁核对先于 LOAD | 可信湖仓及直连源挂载、仅本源降级，待 P1-11/P2-01 |
| 08 S-05 / 15 D-07/D-08 | 512 MiB 真超限、后续查询正常；worker 256 MiB/2 GiB spill 内3000万组计算成功；关闭后删除自建目录，不清理他租户/替换/已有目录 | worker 连接正式 jobs/配额，容器资源及全路径错误体 |
| 08 S-06 | 专用游标中断与恢复、父连接不能替代游标；tenant+query UUID主动取消、错租户拒绝、timeout/cancel竞争、async调用者取消、行数上限 | HTTP 409/504，渠道时限与重负载延迟、线程泄漏指标 |
| 08 S-07 | 真 DuckDB 并行、租户独立、队列限制、换代并发及晚截止拒绝 | 网关按用户并发、HTTP 429 |
| 08 S-08 | cache单飞/换代/排空/LRU/空闲/关闭/进程PID保护；native stall 模拟不占控制锁 | 真实源配置哈希/活跃租户预热、连接预算 |
| 08 S-09 | 全活/构造/排空/关闭失败的预算，Settings显式值或容器额度60% | 容器内存及生产多 worker 实测 |
| 15 V-18 / D-09 / 17-09 | 引擎工厂及测试限定 EngineProbe，无产品执行器替换入口；真实限制与反例 | 网关拒绝危险 SQL、全租户与进程隔离验收 |
| 21 V2 / G1-12 / R-03/R-07/R-13/R-14 | 见下表 | 容器、压力下中断、性能与偶发慢加载需独立复测 |

## V2 迁移口径

以下为原 V2 测试名称对应的新产品证据；不把旧 PoC 原样执行算成生产迁移。
- session settings / arbitrary local read / filename replacement / other tenant files / outside COPY / ATTACH external / locked config / Python replacement / no statement timeout：`test_factory.py`、`test_v2_snapshot.py`。
- own file read/copy in allowed directories / in-memory ATTACH / variable、search_path / extension listing：`test_v2_snapshot.py` 真实正控发现。它们只能由网关与 OS 边界兜住，不宣称锁本身能挡住。
- readonly filesystem：`test_v2_snapshot.py` 在授权的合成 snapshot 目录验证权限；不等于 Docker volume 或湖表。
- install、late load、file-path load、remote HTTP/S3、temporary/persistent secret、offline load：`tests/live/engine/test_v2_extensions.py` 真实五扩展，运行期禁止自动下载安装。持久密钥现配置为 false，报更明确 InvalidInputException。
- resource memory failure / spill / timeout / cursor interrupt（含 parent 不生效）：`test_cache_query.py`、`test_async_query.py`、`test_worker.py`、`test_v2_snapshot.py`。
- allowed_directories 不能作为 connect 启动参数：生产工厂实际建连接后设置并复核；原始逆序反例仍在 PoC。
- tenant_lake_still_usable、attached_catalog_blob、other_tenant_lake、attach_must_precede_lockdown、lake read-only/DML：真正湖仓挂载未完成，不能用 snapshot 替代湖仓正控；CPU/墙钟 1/2/4 线程量化、相对性能及完整 V2 49 条迁移仍未宣称通过。

## 扩展锁及许可证

`deploy/duckdb-extensions.lock` 是 linux_amd64；`deploy/duckdb-extensions.linux_arm64.lock` 是 linux_arm64。
两组都是官方 v2.0.1 五个实际未压缩文件 SHA-256，版本为实际 extension_version 短提交；amd64 真实加载，arm64 gzip/ELF/aarch64/footer ABI+platform+commit 验证，没有 ARM 环境运行证明。
官方 https://github.com/duckdb/duckdb-mysql 说明发行二进制静态链接 LGPL v2.1 MariaDB Connector/C，故开发锁标 MIT+LGPL-2.1；违反《02》仅允许未修改 LGPL 动态库并登记的口径，发布待法务/架构决策。其他扩展上游代码 MIT，不替代完整传递 SBOM/漏洞扫描。P1-19 只消费真实锁，不能默许发布未批准静态 LGPL。

最终实测：锁定环境 `DF_TEST_GATE=1`，实际扩展路径已提供，87 passed、0 failed、0 skipped；行覆盖 787/865 = 90.98%，综合覆盖 90%，严格 mypy 16 文件、Ruff 检查/格式通过。79 个非 live，8 个 live。Settings adapter 从已校验设置构造 snapshot 配置；缺显式预算与已知容器上限即失败，不自行假定宿主内存。未接入 HTTP/gateway。
