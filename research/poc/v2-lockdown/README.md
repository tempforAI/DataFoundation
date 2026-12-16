# V2 DuckDB 引擎锁定实测

验证《02-总体架构》第 9 节「DuckDB 运行期安全基线」是否成立:先挂载租户湖仓,再关外部访问、只放行湖仓目录、锁定配置、关自动安装与自动加载;然后逐项看能不能读本机文件、写文件、挂新库、装或加载扩展、改配置、远程读取;湖仓是否仍可用;内存与线程上限是否生效;中断与超时怎么做。结论与数字见 [RESULT.md](RESULT.md)。

| 文件 | 作用 |
|---|---|
| `lockdown.py` | 推荐的锁定会话建立函数 `open_locked_session`,以及按超时中断的 `run_with_timeout` |
| `prepare.py` | 预装扩展(ducklake、httpfs)到 `work/extensions`,模拟镜像构建时预装;只需联网一次 |
| `resource_probe.py` | 在子进程里跑重查询,量内存上限、线程数(输出一行 JSON) |
| `conftest.py` | 每轮测试在临时目录新建 4 个 DuckLake 湖仓:本租户、他租户、可写、操作系统只读 |
| `test_lockdown.py` | 逐项断言(49 条);名字带 `finding` 的用例记录的是「锁定挡不住、要靠网关或操作系统兜底」的实测行为 |

## 复现步骤

以下命令都在本目录执行。V2 复用 V1 的虚拟环境(依赖是其子集),不需要 Docker。

```bash
# 0. 若还没有 V1 的虚拟环境
(cd ../v1-rewrite && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt)

# 1. 预装扩展到 work/extensions(联网一次;work/ 已被仓库忽略)
../v1-rewrite/.venv/bin/python prepare.py

# 2. 跑全部断言(约 15 秒;资源类用例会起子进程)
../v1-rewrite/.venv/bin/python -m pytest -q

# 3. 单独看资源数字
../v1-rewrite/.venv/bin/python resource_probe.py memory 256MiB ''
mkdir -p work/spill && ../v1-rewrite/.venv/bin/python resource_probe.py memory 256MiB "$PWD/work/spill"
for n in 1 2 4 8; do ../v1-rewrite/.venv/bin/python resource_probe.py threads $n; done
```

也可以单独建环境:`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`,再把上面的 `../v1-rewrite/.venv` 换成 `.venv`。
