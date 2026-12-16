# V4 湖仓多租户实测(DuckLake,目录存 Postgres)

验证《02-总体架构》第 9 节湖仓选型用于多租户:每租户独立目录、隔离、写入与合并、快照与维护、并发、元数据库开销。结论与数字见 [RESULT.md](RESULT.md)。

| 文件 | 作用 |
|---|---|
| `common.py` | 元数据库与租户库账号准备、DuckLake 挂载、会话锁定、文件与元数据统计 |
| `check_isolation.py` | 项 1/2/6:每租户 schema 方案与独立库对照、越权尝试矩阵、凭证回显 |
| `bench_write.py` | 项 3/4/6:建表、插入 100 万行、MERGE 10 万行变更、快照与时间回溯、维护函数、元数据占用 |
| `bench_concurrency.py` | 项 5:多进程一写一读 60 秒、两写同表、两进程更新同表、写入与合并小文件并行 |
| `tests/test_v4.py` | 关键结论断言(live 用例会重建 `df_meta` 库) |
| `results/*.json` | 各脚本输出的原始数字(提交入库);`work/` 放湖仓数据与临时文件(不入库) |

布局:Postgres 库 `df_meta` 里每租户一个 schema(`lake_t1`、`lake_t2`),属主是该租户专用的库账号(`df_lake_t1`、`df_lake_t2`);数据文件在 `work/lake/<租户>/`。测试口令是明显的测试值,只用于本机 Docker 实测容器。

## 复现步骤

在本目录执行。V4 只依赖 duckdb、psycopg、pytest,直接复用 `../v3-perf/.venv`(先按 v3 的 README 建好);也可以单独建:

```bash
# 0. 环境(二选一)
PY=../v3-perf/.venv/bin/python
# uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt && PY=.venv/bin/python

# 1. Postgres 测试容器(与 v3 同名同端口;v3 已起则跳过)
docker run -d --name dfpoc-pg --memory=1g -p 127.0.0.1:56432:5432 \
  -e POSTGRES_PASSWORD=dfpoc_test_only -v dfpoc-pg-data:/var/lib/postgresql/data pgvector/pgvector:pg16
until docker exec dfpoc-pg pg_isready -U postgres >/dev/null; do sleep 1; done

# 2. 扩展:首次联网装到 work/duckdb_ext,之后离线 LOAD
$PY -c "from common import ensure_extensions; ensure_extensions()"

# 3. 实测(每个脚本开头都会重建 df_meta 与 work/lake,互相独立;结果写到 results/)
$PY check_isolation.py
$PY bench_write.py
$PY bench_concurrency.py      # 约 3 分钟

# 4. 断言(live 用例会再次重建 df_meta)
$PY -m pytest -v
# 没有起测试容器时只跑离线用例(标了 live 的用例需要容器):
$PY -m pytest -v -m "not live"

# 5. 清理
docker rm -f dfpoc-pg
docker volume rm dfpoc-pg-data
rm -rf work
docker ps -a | grep dfpoc   # 应无输出
```
