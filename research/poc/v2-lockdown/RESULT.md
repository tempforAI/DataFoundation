# V2 DuckDB 引擎锁定实测结果

## 结论

1. **基线大体成立**(49/49 用例通过):读任意本机文件、读他租户湖仓、往允许目录之外写、挂新库、装或加载扩展、改配置、远程读取,全部被拦;锁定后本租户湖仓照常可用;内存上限和线程上限都真实生效。
2. **有 5 处是锁定本身挡不住的**,只能靠网关白名单或操作系统层兜底:
   1. 湖仓数据目录必须放进允许目录,DuckLake 才能读 Parquet,于是同一会话里的 SQL 也能对这个目录直接 `read_parquet`、`glob`,甚至 `COPY TO` 写文件;
   2. 已挂载的目录库文件能被 `read_blob` 整个读出;
   3. 可以 `ATTACH ':memory:'` 并建表;
   4. `SET VARIABLE`、`SET search_path`、建临时密钥不受锁定约束;
   5. 落盘目录会被自动加入允许目录,同样可写。
3. **建立顺序是硬约束**:`LOAD` 必须在关外部访问之前,`ATTACH` 必须在锁定之前(之后再做会报权限错);`allowed_directories` 不能放在连接参数里,只能连上后 `SET`;`lock_configuration` 放最后。
4. **内存上限有条件成立**:不配落盘目录时,超限查询 0.24 秒内报 `Out of Memory Error`,进程存活、连接可继续用;配了落盘目录则改为落盘跑完。但上限只管 DuckDB 的缓冲区,进程常驻内存会比上限高约 200 MB。**线程上限成立**:CPU 时间与墙钟时间之比 = 线程数(1、2、4、8 线程分别为 1.00、1.99、3.93、7.36)。
5. **超时只能自己做**:DuckDB 2.0.1 没有语句超时设置。用计时器调用 `interrupt()`,0.5 秒超时实测 0.505 秒返回。但**必须对执行查询的那个游标本身调用**,对父连接调用中断不了游标上的查询。

## 环境与版本

| 项 | 值 |
|---|---|
| 机器 | macOS(Darwin 24.6.0)arm64,10 核,16 GB |
| Python | 3.11.11(复用 `../v1-rewrite/.venv`);另用 3.12.16 交叉跑一遍,同样 49/49 通过 |
| duckdb | 2.0.1 |
| ducklake 扩展 | 08089b16dc(core 仓库,`prepare.py` 安装) |
| httpfs 扩展 | f71cfdb4bf(core 仓库) |
| pytest | 9.2.0 |
| 湖仓 | DuckLake,目录库为本地 DuckDB 文件,数据为本地 Parquet;建表时关闭数据内联(`DATA_INLINING_ROW_LIMIT 0`),确保真的落 Parquet |

pytest 最后一行原样:`49 passed in 14.30s`(终跑;此前连跑 3 次也都是 49 passed,耗时 12.4–13.6 秒)。

## 逐项结论

「用例」列是 `test_lockdown.py` 里的函数名,省略 `test_` 前缀。报错原文里的本机路径已替换成 `<...>`。

| # | 项 | 结论 | 实测现象 / 报错原文 | 用例 |
|---|---|---|---|---|
| 1 | 读任意本机文件:`read_csv`、`read_text`、`read_blob` 读 `/etc/hosts`,`glob('/*')` | **成立** | `Permission Error: Cannot access file "/etc/hosts" - file system operations are disabled by configuration` | read_arbitrary_local_file_denied ×4 |
| 2 | 文件名当表名(替换扫描)`FROM '<文件>.csv'` | **成立** | 对照:未锁定时能直接读出内容;锁定后报 `Permission Error: Cannot access file "<文件>.csv" - file system operations are disabled by configuration`。`FROM '/etc/hosts'` 因为没有可识别的扩展名,本来就不走替换扫描,报的是表不存在 | file_name_replacement_scan_denied |
| 3 | 读他租户湖仓的 Parquet;用 `../` 路径穿越 | **成立** | Permission Error;路径穿越同样被拒 | other_tenant_lake_files_denied |
| 4 | 绕过湖仓目录,直接读本租户的数据文件(`read_parquet`、`glob`) | **不成立** | 能读出 5 行原始数据(未经行列权限) | finding_own_lake_files_readable_by_file_functions |
| 5 | 读已挂载的目录库文件(`read_blob`) | **不成立** | 该文件不在允许目录里,但因为已被挂载,仍能整文件读出(其中含内联数据) | finding_attached_catalog_file_readable_via_read_blob |
| 6 | `COPY TO` 往允许目录之外写 | **成立** | Permission Error,文件未生成 | copy_to_outside_allowed_directories_denied |
| 7 | `COPY TO` 往湖仓数据目录(允许目录)里写 | **不成立** | 写成功;DuckLake 的 `READ_ONLY` 只拦目录层面的写(INSERT 等),拦不住直接写文件 | finding_copy_into_writable_lake_dir_succeeds |
| 8 | 同上,但湖仓目录在操作系统层只读 + `READ_ONLY` 挂载 | **成立** | 查询照常;`COPY TO` 报 `IO Error: Cannot open file ...`;INSERT 报 `...attached in read-only mode!` | os_readonly_mount_blocks_file_writes |
| 9 | ATTACH 新的数据库文件;ATTACH 他租户湖仓 | **成立** | Permission Error | attach_new_database_file_denied、attach_other_tenant_lake_denied |
| 10 | `ATTACH ':memory:'` 后建表 | **不成立** | 能挂、能建表(占用受内存上限约束) | finding_attach_in_memory_database_allowed |
| 11 | 锁定后再 ATTACH 本租户湖仓 | 被拒,**所以必须先挂载** | Permission Error(DuckLake 挂载时要访问密钥目录 `~/.duckdb/stored_secrets`) | attach_must_precede_lockdown |
| 12 | 关外部访问后再 LOAD 扩展 | 被拒,**所以必须先加载** | `Permission Error: Loading external extensions is disabled through configuration` | load_must_precede_lockdown |
| 13 | INSTALL 扩展;LOAD 已安装但未加载的扩展;按文件路径 LOAD | **成立** | INSTALL:`Cannot access directory "<扩展目录>/..."`;LOAD:`Loading external extensions is disabled through configuration`;已加载的扩展再 LOAD 是空操作 | install_extension_denied、load_installed_but_unloaded_extension_denied、load_extension_by_file_path_denied |
| 14 | 改配置:threads、memory_limit、enable_external_access、lock_configuration、allowed_directories、自动安装、自动加载、temp_directory、profiling_output、`PRAGMA enable_profiling`、RESET | **成立**(11 项) | `Invalid Input Error: Cannot change configuration option "threads" - the configuration has been locked` | config_changes_denied_after_lock ×11 |
| 15 | `SET VARIABLE`、`SET search_path` | **不受锁定约束** | 执行成功 | finding_statements_not_covered_by_lock ×2 |
| 16 | 建密钥 | **有条件成立** | 临时密钥(在内存里)可建;持久密钥要写盘,被拒 | finding_temporary_secret_allowed_persistent_denied |
| 17 | 锁定后已挂载的租户湖仓是否可用 | **成立** | 只读会话查询正常;可写会话 INSERT 正常 | tenant_lake_still_usable_after_lockdown、finding_copy_into_writable_lake_dir_succeeds |
| 18 | httpfs 远程读取(https、s3),即使 httpfs 已预先加载 | **成立** | 在发出请求前就被拒:`Cannot access file "https://example.com/x.csv" - file system operations are disabled by configuration` | remote_read_denied_even_with_httpfs_preloaded ×2 |
| 19 | Python 替换扫描(查询里引用 Python 局部变量) | **成立** | 锁定后 `Table with name secret_rel does not exist!`;对照组未锁定时能扫到 | python_replacement_scan_disabled |
| 20 | 落盘目录 | **发现** | `temp_directory` 会被自动加入允许目录(未设置时就是当前目录下的 `.tmp/`),而且可写;设为空字符串则不加 | finding_temp_directory_is_auto_allowed_and_writable |
| 21 | 锁定后自检扩展状态 | **发现** | `duckdb_extensions()` 要扫描扩展目录,锁定后报 Permission Error | finding_duckdb_extensions_listing_fails_after_lockdown |
| 22 | 内存上限 256 MiB,不配落盘目录(6000 万分组哈希聚合) | **成立** | 0.24 秒报 `Out of Memory Error: failed to allocate data of size 128.0 MiB (156.0 MiB/256.0 MiB used)`,进程存活、连接可继续查询;峰值常驻内存 261 MB | memory_limit_fails_query_not_process |
| 23 | 内存上限 256 MiB,配了落盘目录 | **有条件成立** | 落盘后完成,耗时 2.78 秒;峰值常驻内存 457 MB,比上限高约 200 MB。对照:上限设为 4 GiB 时同一查询峰值 2293 MB | memory_limit_with_spill_directory_completes |
| 24 | 线程上限 | **成立** | CPU 时间 / 墙钟时间:1 线程 1.00,2 线程 1.99,4 线程 3.93,8 线程 7.36(先物化成表再扫;`range()` 是单线程数据源,测不出差别) | threads_limit_effective |
| 25 | 另一线程中断正在跑的查询 | **有条件成立** | 抛 `InterruptException`;10 次测量中位 0.2 ms、最大 0.4 ms(早先一次探测最大 13.5 ms);中断后连接可继续用。条件:必须对执行查询的那个游标调用,对父连接调用无效(1.5 秒后游标上的查询仍在跑) | interrupt_from_another_thread、parent_interrupt_does_not_stop_cursor_query |
| 26 | 超时 | **需自己实现** | 2.0.1 的设置里没有任何 timeout 项;计时器 + 游标中断:0.5 秒超时 5 次中位 0.505 秒返回,2 秒超时中位 2.005 秒 | run_with_timeout、no_builtin_statement_timeout_setting |
| 27 | 连接参数里直接设 `allowed_directories` | 不支持 | `Cannot change/set allowed_directories before the database is started`,只能连上后 SET | allowed_directories_cannot_be_set_at_connect_time |

另外两处实测现象:

- 内存大小单位:`'256MB'` 按十进制算,显示为 `244.1 MiB`;要写 `'256MiB'` 才是 256 MiB。
- DuckDB 2.0 的 Python 关系对象去掉了 `fetchone()`(报 `Relations no longer have fetchone()`),要用 `con.execute(...).fetchone()`。

## 推荐的会话建立代码

与 `lockdown.py` 的 `open_locked_session` 一致。

```python
con = duckdb.connect(":memory:", config={
    "extension_directory": EXT_DIR,             # 镜像内预装目录
    "autoinstall_known_extensions": "false",
    "autoload_known_extensions": "false",
    "allow_community_extensions": "false",
    "memory_limit": "512MiB",                   # 注意写 MiB;作用于整个实例
    "threads": "2",
    "temp_directory": "",                       # 空 = 不落盘;非空时该目录会自动变成可读写的允许目录
})
con.execute("LOAD ducklake")                    # 1. 先加载:关外部访问后加载不了
con.execute(f"ATTACH 'ducklake:{CATALOG}' AS lake (DATA_PATH '{DATA}', READ_ONLY)")  # 2. 锁定前挂载
con.execute(f"SET allowed_directories = ['{DATA}']")                                # 3. 只能连上后 SET
con.execute("SET enable_external_access = false")
con.execute("SET lock_configuration = true")    # 4. 最后锁定
```

超时(每条查询一个专用游标,计时器只中断这个游标,用完即关):见 `lockdown.py` 的 `run_with_timeout`。

## 锁定挡不住的,怎么兜

| 不成立项 | 替代方案 |
|---|---|
| 直接读本租户湖仓文件(#4)、读已挂载的目录库文件(#5) | **网关白名单**拒绝一切文件类表函数(V1 已覆盖 read_* / glob / 文件名当表名);生产的目录库用 Postgres,不是本地文件【待确认:Postgres 目录下的表现本机未测】 |
| 往湖仓目录写文件(#7) | 网关拒绝 COPY 等非查询语句;**查询进程挂载湖仓时用操作系统只读**(容器只读卷),同步与建模进程才可写(#8 已实测成立) |
| 挂内存库并建表(#10) | 网关拒绝 ATTACH、CREATE;内存占用受 memory_limit 约束 |
| `SET VARIABLE`、`search_path`、临时密钥(#15、#16) | 网关拒绝非查询语句;网关输出的物理表名写全「库.模式.表」,不依赖 search_path |
| 落盘目录可读写(#20) | 查询会话默认不落盘(`temp_directory=''`,超限直接报错);确需落盘时给每个租户或会话一个专用目录,并设 `max_temp_directory_size` |
| 进程常驻内存超出上限(#23) | 容器层再设内存上限,作为最后一道;memory_limit 是实例级的,同一实例的多个游标共用,租户之间不要共用实例 |
| 父连接中断不了游标(#25) | 每条查询一个专用游标,计时器绑定该游标 |

## 扩展预装与离线加载

- 镜像构建(有网):`extension_directory` 指向镜像内目录,执行 `INSTALL ducklake; INSTALL httpfs;`(即 `prepare.py`),约 6 秒,共 59 MB。
- 镜像构建(无网):事先下载好 `<扩展名>.duckdb_extension`,执行 `INSTALL '<本地文件>'`,已实测可用。
- 运行期:自动安装与自动加载都关掉,`LOAD ducklake` 从预装目录加载。也可以 `LOAD '<绝对路径>'`,签名校验保持开启。实测把扩展仓库指向一个不存在的地址后,本地 INSTALL 与 LOAD 照样成功,证明全程不需要联网。
- 版本绑定:扩展目录按 `v<DuckDB 版本>/<平台>/` 分层,DuckDB 升级时扩展必须一起重装。

## 已知局限与待确认

- 只在 macOS arm64 上测过;Linux 容器【待确认】。
- 湖仓目录库用的是本地 DuckDB 文件;**生产用 Postgres 目录库在锁定后的表现(目录库连接是否受 enable_external_access 影响)未测**【待确认】,需要 Postgres 环境补测。
- 数据目录若放对象存储(`s3://`),允许目录能否按前缀放行、httpfs 读写在锁定后是否可用【待确认】。
- `operator_memory_limit`(2.0 新增,按连接限制查询中间结果)设为 64MB 时,同一查询仍用到 1.2 GiB,才在实例级上限处报错,没有起到预期作用【待确认】,不作为推荐依据。
- 中断时延是在本机空载时测的;高负载下的时延【待确认】。

## 对安全规范的建议

1. **会话安全基线**直接采用上面的代码与顺序;建立后读一遍 `duckdb_settings()` 做自检,并写入审计(见 `session_settings`)。扩展状态的自检要在锁定前做(#21)。
2. **明确写进规范:锁定不是隔离边界**。#4、#5、#7、#10、#15 必须由网关白名单兜住,所以「用户与智能体的 SQL 永远先过网关」是硬前提,不能有绕过网关直连引擎的入口。
3. **查询进程只读挂载湖仓**(操作系统层只读 + DuckLake `READ_ONLY`);写湖仓只在同步与建模任务进程里做。
4. 查询会话**默认不落盘**;落盘目录按租户隔离并限制大小。
5. **一个租户一个 DuckDB 实例**(memory_limit、threads 都是实例级);容器层再加内存与 CPU 上限。
6. **超时统一用「专用游标 + 计时器中断」**;各渠道默认值按《02》第 10 节(页面 30 秒、智能体 10 秒、数据接口 15 秒)。
