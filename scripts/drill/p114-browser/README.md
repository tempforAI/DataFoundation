# P114 手动真实浏览器与双仓合成组件试验

此目录是显式手动 Linux 合成组件试验，不是默认 pytest 用例、不是 skip、不是发布闸门或正式 Docker Compose 隔离验收。浏览器必须由操作者明确提供，不自动下载、替换或声称满足仓库锁定版本。缺失真实依赖、监听权限或任一组件时入口失败。仅获准的独立测试环境，不访问用户已有服务或真实客户数据。

## 前置条件

- 两个仓库精确冻结源码；先记录提交/tree/文件 manifest、实际构建产物和浏览器版本及 SHA256。
- DF server 源码与该源码锁定的 Python 3.12 虚拟环境、真正构建的 DF web/dist；Ontology 真实 Go 服务二进制、行业包、构建的前端 dist、真实 agent 源码及锁定虚拟环境。
- PostgreSQL 16 官方二进制目录（需匹配 pgvector、UTF8 和 en_US.utf8 locale）；DF 已审核的 DuckDB 扩展目录包含精确 duckdb-extensions.lock 及对应平台真实二进制。不下载扩展、不连已有库。
- Node、Playwright package 目录、显式 Chromium 可执行文件。此前组件验证使用 Chromium 131，不能代替锁定 160。
- 非 root Linux 用户，可读同 UID 进程 /proc 监听证据、足够 CPU/RAM/磁盘；指定专属空闲连续五端口、独立输出父目录，不与性能测量共用资源窗口。

## 使用

变量仅代表操作者已确认的绝对路径，不含凭据：

    python3 scripts/drill/p114-browser/run.py --synthetic-confirm \
      --df-server "$DF_SERVER" --df-python "$DF_PYTHON" --df-dist "$DF_DIST" \
      --zens-bin "$ZENS_BINARY" --zens-packs "$ZENS_PACKS" --zens-dist "$ZENS_DIST" \
      --agent-source "$AGENT_SOURCE" --agent-python "$AGENT_PYTHON" \
      --pg-bin "$PG_BIN" --extensions "$DF_EXTENSIONS" \
      --node "$NODE" --playwright "$PLAYWRIGHT_PACKAGE" --chromium "$CHROMIUM" \
      --output-parent "$PRIVATE_TEST_OUTPUT" --base-port "$FIVE_FREE_PORTS_START"

五个端口顺序分别为 ZenS PG、DF PG、ZenS HTTP、DF HTTP、Agent HTTP，全部 IPv4 回环。入口在显式父目录随机创建独立运行目录，按用户逐端口锁且预检真实绑定，无关进程抢占时拒绝健康确认。只停止本次启动的服务和新建库，不触及其他实例，无全局清理。两个新 PG 集群独立随机 SCRAM 口令；临时 initdb 私有口令文件立即删除。无用户提供 DSN、主用户口令或配对码选项，所有业务密钥现场生成。清空子进程环境、独立 HOME/运行目录，不读用户 .env，不安装依赖。浏览器仅访问单一 DF HTTP origin；实际合成 SSO HTTP 所得 cookie 经内存管道传递，不写浏览器状态文件、argv 或日志。私有日志可能含合成环境信息，不入库、不转发未经审核的原始日志；试验后自行清理本次运行目录。

通过条件：实际 Go/Agent 启动及两独立库、真实 DF SSO/文件上传/不可变落地/列审批；真实 Chromium 加载构建产物并输入映射，保存 POST201；打开运行确认前零额外 mutation，确认后 POST202；页面刷新实际终态、DF PG 同一 run/job 完成、2 条写入；Go GET 核两个实际持久设备码、HTTP access 日志恰一条 SA POST upsert 200。实际 10,001 行元数据拒绝及故意低估元数据后 worker 完整读仍拒绝；撤销 scope 后两真实目标拒绝。仅入口 rc=0 且两个数据库和服务已停止才报告通过。

边界：试验调用真实 app factory，并与生产入口相同方式装配 coordinator/worker，真实 UI/API/Go HTTP；使用合成 cgroup fixture 验证组件预算，不是实际 cgroup 容器准入、独立生产 worker 进程、正式双端部署、生产规模或锁定浏览器版本证明；合成 SSO cookie 来源于实际 HTTP SSO，不冒称真实浏览器内完成了 ZenS SSO。此可移植入口新增 SCRAM、端口锁/启动检查，须独立实测才进入正式仓库。
