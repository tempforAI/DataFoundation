# V1 SQL 网关权限改写实测

验证《02-总体架构》第 7 节「所有取数都经 SQL 网关」的做法是否可行:用 sqlglot 解析 DuckDB 方言 SQL,语法白名单默认拒绝,把每个基表引用换成「安全派生表」(只含可见列、脱敏列换成脱敏表达式、注入行过滤),再交给 DuckDB 执行。结论与数字见 [RESULT.md](RESULT.md)。

| 文件 | 作用 |
|---|---|
| `gateway.py` | 最小网关:解析 → 白名单 → 名称解析 → 授权 → 列校验 → 改写 → 外层 LIMIT → 输出自检;白名单清单在文件顶部 |
| `conftest.py` | DuckDB 内存库样例表、目录、主体策略 |
| `test_gateway.py` | 有限用例集(181 条),每条断言「放行且结果正确」或「拒绝且错误类别正确」 |
| `bench.py` | 改写开销基准(每类查询连续改写 N 次) |

## 复现步骤

以下命令都在本目录执行,不需要 Docker,也不联网(装包除外)。

```bash
# 1. 隔离虚拟环境(.venv 已被仓库忽略)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. 跑用例集
.venv/bin/python -m pytest -q

# 3. 改写开销(1000 次)
.venv/bin/python bench.py 1000
```

V2(`../v2-lockdown/`)复用这里的 `.venv`。
