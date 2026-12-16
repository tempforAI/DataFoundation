# V3 资源与性能实测

验证《02-总体架构》第 3.2 节分档资源、第 9 节 DuckDB 选型与第 10 节质量目标(千万行 p95 ≤ 3 秒、单查询 512 MB / 2 线程)。结论与数字见 [RESULT.md](RESULT.md)。

| 文件 | 作用 |
|---|---|
| `common.py` | 测试库连接参数、DuckDB 实例构造(关自动安装/加载)、RSS 采样、分位数、机器信息 |
| `setup_sources.py` | 在容器里建「客户数据源」:MySQL 订单 100 万行、PG 支付 100 万行 + 客户 10 万行,只读账号 `df_reader` |
| `gen_parquet.py` | 生成设备读数 Parquet:100 万行、1000 万行 |
| `app.py` | 被测的最小 FastAPI + DuckDB 服务 |
| `bench_service_memory.py` | 项 1 常驻内存:空闲 RSS、10 并发查询峰值 RSS |
| `bench_local.py` | 项 2 本地分析:常见聚合 p50/p95、峰值内存、512MB/2 线程下是否溢出或报错 |
| `bench_federation.py` | 项 3 联邦查询:ATTACH 耗时、过滤/聚合/跨源关联耗时与内存、源端日志判下推 |
| `bench_conn_overhead.py` | 项 4 每查询新建实例 vs 复用,每租户实例内存 |
| `check_offline_ext.py` | 扩展离线预装验证(在 Linux 容器里跑) |
| `tests/test_v3.py` | 关键结论断言 |
| `results/*.json` | 各脚本输出的原始数字(提交入库);`work/` 放数据与临时文件(不入库) |

测试库口令(`dfpoc_test_only` 等)是明显的测试值,只用于本机 Docker 实测容器。

## 复现步骤

以下命令都在本目录执行。

```bash
# 1. Python 3.12 虚拟环境(二选一)
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt
# python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt

# 2. 测试容器(端口只绑本机;各限 1 GB 内存)
docker run -d --name dfpoc-pg --memory=1g -p 127.0.0.1:56432:5432 \
  -e POSTGRES_PASSWORD=dfpoc_test_only -v dfpoc-pg-data:/var/lib/postgresql/data pgvector/pgvector:pg16
docker run -d --name dfpoc-mysql --memory=1g -p 127.0.0.1:53306:3306 \
  -e MYSQL_ROOT_PASSWORD=dfpoc_test_only -v dfpoc-mysql-data:/var/lib/mysql mysql:8.4
until docker exec dfpoc-mysql mysqladmin -uroot -pdfpoc_test_only ping --silent 2>/dev/null; do sleep 2; done

# 3. 准备数据(首次运行会联网把 DuckDB 扩展装到 work/duckdb_ext)
.venv/bin/python setup_sources.py
.venv/bin/python gen_parquet.py

# 4. 实测(各脚本把结果写到 results/;跑的时候别同时跑别的重负载)
.venv/bin/python bench_service_memory.py
.venv/bin/python bench_local.py
.venv/bin/python bench_federation.py
.venv/bin/python bench_conn_overhead.py

# 4b. 在 Linux 容器里限 4 CPU / 2 GB 复跑本地分析与常驻内存(更接近目标部署形态;
#     容器里首次会联网把 linux 版扩展装到 work/duckdb_ext)
docker run --rm --name dfpoc-bench-linux --cpus=4 --memory=2g -v "$PWD":/poc -w /poc python:3.12-slim \
  sh -c "pip install -q --root-user-action=ignore duckdb==2.0.1 psutil==7.2.2 && python bench_local.py --tag local_linux_4c2g"
docker run --rm --name dfpoc-svc-linux --cpus=4 --memory=2g -v "$PWD":/poc -w /poc python:3.12-slim \
  sh -c "pip install -q --root-user-action=ignore -r requirements.txt && python bench_service_memory.py --tag service_memory_linux_4c2g"

# 4c. 扩展离线预装验证:先有网安装到目录,再在断网容器里只 LOAD
#     (duckdb 包也在联网容器里装进 work/pylib_linux,断网容器靠 PYTHONPATH 使用)
docker run --rm --name dfpoc-ext-install -v "$PWD":/poc -w /poc python:3.12-slim \
  sh -c "pip install -q --root-user-action=ignore --target work/pylib_linux duckdb==2.0.1 \
         && PYTHONPATH=work/pylib_linux python check_offline_ext.py install work/ext_linux"
docker run --rm --name dfpoc-ext-offline --network none -v "$PWD":/poc -w /poc python:3.12-slim \
  sh -c "PYTHONPATH=work/pylib_linux python check_offline_ext.py offline work/ext_linux" > results/offline_ext.json

# 5. 断言(live 用例需要容器在跑)
.venv/bin/python -m pytest -v
# 没有起测试容器时只跑离线用例(标了 live 的用例需要容器):
.venv/bin/python -m pytest -v -m "not live"

# 6. 清理:删容器、卷、实测数据
docker rm -f dfpoc-pg dfpoc-mysql
docker volume rm dfpoc-pg-data dfpoc-mysql-data
rm -rf work
docker ps -a | grep dfpoc   # 应无输出
```

## DuckDB 扩展:是否需要联网、怎么离线预装

- `INSTALL postgres / mysql / ducklake` 需要联网:从官方扩展仓库下载对应平台的二进制(本次三个共 129 MB,每个约 3 秒)。
- 离线做法(4c 步已实测):镜像构建阶段(有网)执行 `INSTALL`,把 `extension_directory` 打进镜像;运行期设
  `autoinstall_known_extensions=false`、`autoload_known_extensions=false`,只 `LOAD`。也可以把
  `.duckdb_extension` 文件拷进内网后 `INSTALL '<文件路径>'`。扩展目录按 DuckDB 版本和平台分子目录
  (如 `v2.0.1/linux_arm64/`),升级 DuckDB 要重新预装。
