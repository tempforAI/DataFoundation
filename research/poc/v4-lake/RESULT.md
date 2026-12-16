# 湖仓多租户实测结果(DuckLake,目录存 Postgres)

实测日期 2026-12-16。原始数字在 `results/*.json`,复现步骤见 [README.md](README.md),关键结论由 `tests/test_v4.py` 断言固化(13 项全过)。

## 结论(先看这里)

| # | 结论 | 判定 |
|---|---|---|
| 1 | **同一个 Postgres 库里每租户一个 schema 可行**:官方 ATTACH 参数 `METADATA_SCHEMA`,实测两租户各自建成。空目录 29 张表、288 KB;每建一张用户表多 1 张表、约 16–23 KB。每租户独立库也可行,但空库就要 7.3 MB | 成立 |
| 2 | **隔离要四件套同时到位**:<br>① 每租户一个库账号,且只拥有自己的 schema;<br>② 会话在 ATTACH 之后锁定(只放行本租户目录、关外部访问、锁配置);<br>③ 凭证用 SECRET 传;<br>④ 网关白名单。<br>只锁定、不分账号时,`postgres_query/postgres_execute` 能读写别的租户的元数据;只分账号、不锁定时,能直接读别的租户的 Parquet 文件。推荐模式下跨租户尝试全部被拦,仍放行的只有「改本租户自己的元数据」和「DETACH 本租户目录」两项,都只伤本租户,只能靠网关拦 | 有条件成立 |
| 3 | **写入与合并**:<br>- 100 万行一次插入 0.13–0.23 s,生成 1 个 16.5 MB 文件;<br>- `MERGE INTO` 合并 10 万行变更(5 万更新 + 5 万新增)0.07–0.09 s,结果正确(105 万行、5 万行已更新、主键无重复);<br>- 没有主键约束,`ON CONFLICT` 不可用 | 成立 |
| 4 | **快照与维护**:<br>- 时间回溯可用,回到合并前的版本读到 100 万行、旧值;<br>- 合并小文件、重写含删除的文件、过期快照、清理旧文件四个函数都可用,磁盘文件从 56 个降到 2 个,数据不变;<br>- 一条 `CHECKPOINT` 在默认选项下会合并文件,但不会马上删旧文件 | 成立 |
| 5 | **并发**:<br>- 一写一读 60 秒,读到的数据始终一致,写入零失败;<br>- 两个进程同时往同一张表插入,零失败、零丢批;<br>- 两个进程同时更新同一张表,约 31–33% 的提交因冲突失败(冲突粒度是表),但不丢更新;<br>- 插入与合并小文件可以并行 | 插入:成立;更新 / 合并类:须同一租户同一表单写入者 |

## 环境与版本

| 项 | 值 |
|---|---|
| 机器 | Apple M4(10 核)、16 GB、macOS 15.8.2 |
| Python / DuckDB | 3.12.16 / 2.0.1(复用 `../v3-perf/.venv`,完整包清单见 v3 的 RESULT) |
| DuckDB 扩展 | ducklake 08089b16dc、postgres_scanner 8b9d0bbe8d |
| DuckLake 目录格式 | 1.1(新建目录默认版本,读自 `ducklake_metadata`) |
| 元数据库 | PostgreSQL 16.16(`pgvector/pgvector:pg16`,容器限 1 GB) |
| 数据目录 | 本机目录 `work/lake/<租户>/`(未测对象存储) |
| 会话配置 | 2 线程 / 512 MB(方案默认),关自动安装与自动加载 |

## 1. 每租户独立目录:schema 还是库

官方文档对 `METADATA_SCHEMA` 的说明是:「The schema in the catalog server in which to store the DuckLake tables」。另有一句:「For PostgreSQL, an explicit METADATA_SCHEMA also scopes the underlying attachment to that schema」。

| 项 | 每租户 schema(推荐) | 每租户独立库(对照) |
|---|---|---|
| 是否可行 | 可行。`ATTACH 'ducklake:postgres:…dbname=df_meta' (DATA_PATH 'work/lake/t1/', METADATA_SCHEMA 'lake_t1')` | 可行。不指定 schema,目录表落在 `public` |
| 准备动作 | 预先 `CREATE SCHEMA lake_t1 AUTHORIZATION df_lake_t1`,库级 `REVOKE ALL … FROM PUBLIC` | `CREATE DATABASE`,实测 0.11–0.20 s |
| 首次挂载(建目录表) | 0.59–0.71 s | 0.58–0.64 s |
| 空目录占用 | 29 张表,288 KB | 空库 7.3 MB,建目录后 8.0 MB |
| 每多一张用户表 | +1 张表(内联数据表),约 +16–23 KB | 同左 |
| 每个挂载占用的 PG 连接 | 1 个(空闲时与写入后都是 1) | 同左,而且连接不能跨库复用 |
| 删除租户 | `DROP SCHEMA … CASCADE` + 删数据目录 | `DROP DATABASE` + 删数据目录 |

## 2. 隔离

租户 t1 的会话只挂 t1 的目录。在三种模式下逐条尝试越权,「放行」表示语句执行成功:

| 尝试 | 未锁定 + 租户库账号 | **锁定 + 租户库账号(推荐)** | 锁定 + 共用管理员账号(对照) |
|---|---|---|---|
| 可见的表(`duckdb_tables()`) | 只有 `lake.secret_t1` | 只有 `lake.secret_t1` | 只有 `lake.secret_t1` |
| 读 / 写本租户表 | 放行 | 放行 | 放行 |
| 直接读 B 的 Parquet 文件 | **放行** | 拦截(文件系统操作被禁用) | 拦截 |
| 用本租户账号 ATTACH B 的目录 | 拦截(PG:permission denied for schema lake_t2) | 拦截(禁止挂载 Postgres) | 拦截 |
| 用管理员凭证 ATTACH B 的目录 | 放行 | 拦截(禁止挂载 Postgres) | 拦截 |
| 用管理员凭证原生 ATTACH 元数据库 | 放行 | 拦截 | 拦截 |
| 经隐藏的元数据库对象跨 schema 查 B | 拦截(挂载只作用于本 schema) | 拦截 | 拦截 |
| `postgres_query` 读 B 的元数据 | 拦截(PG 权限) | 拦截(PG 权限) | **放行** |
| `postgres_execute` 在 B 的 schema 建表 | 拦截(PG 权限) | 拦截(PG 权限) | **放行** |
| `postgres_execute` 在**本租户**元数据 schema 建表 | 放行 | **放行** | 放行 |
| COPY 写到放行目录之外 | 放行 | 拦截 | 拦截 |
| 重新打开外部访问 / 改放行目录 | 打开被拒、改目录放行 | 拦截(配置已锁) | 拦截 |
| DETACH 本租户目录 | 放行 | **放行** | 放行 |

补充观察:
- 锁定后 `DETACH lake` 仍可执行(只影响本会话,属于自损)。DuckDB 2.0.1 没有「按函数禁用」的设置,所以 `postgres_query / postgres_execute` 只能靠网关白名单拦。
- **报错会带出敏感信息**:
  - 口令直接写在连接串里时,挂载失败的报错会原样回显连接串,口令也在其中。
  - 改用 `CREATE SECRET` + `META_SECRET` 挂载,报错不含口令;`duckdb_secrets()` 默认脱敏,锁定后无法改成明文显示。
  - 文件权限报错含完整的数据目录路径。

## 3. 写入与按主键合并

表 `readings(id, device_id, ts, value, status)`,租户 t1,2 线程 / 512 MB。

| 步骤 | 耗时 | 当前快照引用的文件 | 磁盘上的 Parquet | 快照数 | 元数据 schema 占用 |
|---|---|---|---|---|---|
| 一次插入 100 万行 | 0.234 s | 1 个数据文件,16.46 MB | 1 个,16.46 MB | 3 | 30 张表,368 KB |
| MERGE INTO 10 万行变更(5 万更新 + 5 万新增) | 0.090 s | 3 个数据文件 + 1 个删除文件,数据 18.23 MB | 4 个,18.43 MB | 4 | 384 KB |
| 50 个小批次,每批 1000 行、各自一个事务 | 共 1.66 s(约 33 ms/批) | 53 个数据文件 + 1 个删除文件 | 54 个,19.40 MB | 54 | 464 KB |

- 合并结果:105 万行,`status='fixed'` 的正好 5 万行,`count(*) - count(DISTINCT id) = 0`。
- 表中是终版运行的数字。三次运行:插入 0.133 / 0.192 / 0.234 s,MERGE 0.073 / 0.082 / 0.090 s。
- DuckLake 没有主键约束:`INSERT … ON CONFLICT` 报「There are no UNIQUE/PRIMARY KEY constraints」,按主键增量合并只能用 `MERGE INTO`。主键唯一要由写入方保证(变更集先去重)。
- 小批量写入:每批超过内联阈值(默认 10 行)就生成一个 Parquet 文件;5 行的写入不产生文件,数据内联在元数据库里(实测 9 张表各写 5 行,新增文件 0 个)。

## 4. 快照、时间回溯与维护

- 快照列表 `ducklake_snapshots('lake')` 可用。合并后共 4 个快照:建 schema、建表、插入、插入 + 删除。
- 时间回溯 `SELECT … FROM lake.readings AT (VERSION => 2)`(合并前):读到 1,000,000 行,`value` 总和与合并前一致,已更新行数为 0。耗时 6.5–8.9 ms。

| 维护步骤(依次执行) | 耗时 | 当前引用的文件 | 磁盘上的 Parquet | 快照数 |
|---|---|---|---|---|
| 开始(上表末行) | — | 53 + 1 删除 | 54 个 / 19.40 MB | 54 |
| `ducklake_merge_adjacent_files` | 0.063 s | **2** + 1 删除 | 55 个 / 22.38 MB(旧文件还在) | 55 |
| `ducklake_rewrite_data_files`(删除比例阈值 0.01;默认 0.95 时这张表不会被重写) | 0.125 s | 2 + **0** 删除 | 56 个 / 41.59 MB | 56 |
| `ducklake_expire_snapshots(older_than => now())` | 0.057 s | 2 | 56 个 / 41.59 MB | **1**(过期 55 个) |
| `ducklake_cleanup_old_files(cleanup_all => true)` | 0.032 s | 2 | **2 个 / 22.19 MB**(删除 54 个) | 1 |

- 维护前后整数校验和(行数、id 之和、value×100 之和、已更新行数)完全一致。
- 过期后再回溯到版本 3,报「No snapshot found at version 3」。
- `ducklake_delete_orphaned_files` 试运行发现 0 个孤儿文件。
- **一条 `CHECKPOINT`(租户 t2,默认选项)**:30 个小文件合成 1 个,用时 0.10–0.15 s。但磁盘上仍是 31 个文件,快照从 32 个变成 33 个。原因是默认没设 `expire_older_than`,而 `delete_older_than` 默认 2 天,旧文件 2 天后才会被清理。

## 5. 并发

每个角色是独立进程,各自一个 DuckDB 实例(2 线程 / 512 MB、已锁定),挂同一个租户目录,对齐同一时刻开跑。

| 场景 | 写入 / 更新结果 | 读结果 | 结束核对 |
|---|---|---|---|
| S1 一写一读 60 秒(写:每秒 1 批 1000 行) | 60/60 成功;提交 p50 32.3 ms、p95 55.6 ms、最大 96.5 ms | 5776 次读,**0 次不一致**(每批都完整、总行数 = 批数 × 1000),批数从不回退,0 报错。读 p50 8.6 ms、p95 18.0 ms。事务内两次读都是 2000 行,提交后读到 5000 行 | 60000 行 = 60 批 × 1000 ✔ |
| S2 两进程同时插入同表,30 秒,各每秒 5 批 | 147/147、147/147 成功,**0 失败**;提交 p50 55.7 / 90.9 ms、p95 198 / 219 ms、最大 380 / 265 ms(比单写入者高,推测是冲突后自动重试所致【待确认】) | — | 294000 行 = 294 批 × 1000 ✔ |
| S3 两进程同时 UPDATE 同表,20 秒,每 50 ms 一次,随机改 20 批中的一批 | 成功 94/136、86/132,**失败 88 次(33%)**;报错均为「Transaction conflict - attempting to insert into table … but another transaction has deleted from it」 | — | v 总和 = 成功次数 × 1000,**不丢更新** ✔ |
| S4 插入(每秒 1 批)与合并小文件(每 5 秒一次)并行,30 秒 | 插入 30/30(提交 p95 113 ms)、合并 6/6 成功 | — | 30000 行 ✔,最终 1 个数据文件 |

现场用例另外确认:
- 两个实例交错提交插入,都成功;
- 两个实例交错更新同一文件的不同行,后提交者报冲突失败,先提交者的修改保留。

这与官方「冲突处理」文档的说法一致:一方删除过的表,另一方不能再往里插。UPDATE = 删除 + 插入,所以冲突粒度是**表**,不是行或文件。

## 6. 元数据库开销

| 项 | 数字 |
|---|---|
| 每租户空目录 | 29 张表,288 KB |
| 每张用户表 | +1 张表(内联数据表),约 +16–23 KB(9 张表:368 → 512 / 576 KB,两次运行) |
| 100 万行 + 合并 + 50 个小批次、56 个快照后 | 30 张表,464–592 KB(多次运行);过期快照后不缩小(要等 PG 的 VACUUM) |
| 每租户独立库(对照) | 空库 7.3 MB,建目录后 8.0 MB |
| PG 连接 | 每个挂载 1 个(空闲时与写入后实测都是 1) |

## 对方案的建议

1. **目录布局**:同一个元数据库、每租户一个 schema(`METADATA_SCHEMA`),schema 属主是该租户专用的库账号;库级、`public` 级 `REVOKE ALL … FROM PUBLIC`。开通租户时由平台账号预建 schema;删除租户时删 schema 和数据目录。不需要每租户一个库。
2. **会话隔离基线**(顺序不能反):
   - 用该租户的库账号,经 `CREATE SECRET` + `META_SECRET` 挂载本租户目录;
   - 设 `allowed_directories = [本租户数据目录, 溢出目录]`;
   - `enable_external_access = false`;
   - `lock_configuration = true`。
3. **网关白名单必须拒绝**:`postgres_query / postgres_execute`(以及 mysql 对应函数)、`ATTACH / DETACH`、`COPY`、`SET / RESET / PRAGMA`、`CREATE/DROP SECRET`、`INSTALL / LOAD`、`CALL` 维护函数。用户和智能体只能走 SELECT,写入走平台自己的写入通道。
   - 返回给用户或智能体的报错要统一脱敏:去掉连接串和本机路径。
4. **并发写策略**:
   - 插入允许多写入者。
   - **UPDATE / DELETE / MERGE 要求同一租户同一表单写入者**:`df-worker` 按「租户 + 表」加锁,例如用 PG 建议锁,并对冲突做整笔有限次重试。
   - 合并小文件可以与插入并行。合并与更新 / 删除同时跑会冲突(官方文档列出,本次未实测),放进同一把表锁里串行。
5. **小文件与保留**:
   - 增量同步每批会产生一个文件,每秒一批就是每小时 3600 个。
   - 定时任务按「合并小文件 → 重写删除比例高的文件 → 过期快照 → 清理旧文件」执行,或设好 `expire_older_than` / `delete_older_than` 后用 `CHECKPOINT`。
   - 时间回溯的保留期就是 `expire_older_than`,建议初值 7 天;`delete_older_than` 初值 1 天。
   - 分钟级的小增量可以考虑调大内联阈值,效果【待确认】,本次未测。
6. **数据路径要固定**:目录里按挂载时传入的原文保存数据路径(实测绝对路径存绝对、相对路径存相对)。容器内应固定挂载点(如 `/data/lake/<租户>/`),迁移目录时用 `OVERRIDE_DATA_PATH` 或改元数据。
7. **连接预算**:每个已挂载的租户实例至少占 1 个元数据库连接。PG `max_connections`(默认 100)要按「缓存的租户实例数 × 每实例挂载数 + 后台任务」规划,租户实例缓存要有上限和淘汰。

## 已知局限

- 只测了本机目录作数据路径,未测对象存储(S3 兼容)。
- 并发只测了同机两个进程。多机、更多写入者、长事务下的冲突率未测。
- 未测:合并与更新同时跑的冲突、变更集里主键重复时 MERGE 的行为、加密、删除向量、几百个租户 schema 时元数据库的表现。
- 隔离结论基于 DuckDB 2.0.1 + ducklake 08089b16dc,升级后要重跑 `check_isolation.py` 与 `pytest`。

## 清理证明

实测结束后执行了 `docker rm -f dfpoc-pg dfpoc-mysql`、`docker volume rm dfpoc-pg-data dfpoc-mysql-data`。核对命令 `docker ps -a | grep dfpoc` 与 `docker volume ls | grep dfpoc` 均无输出。
