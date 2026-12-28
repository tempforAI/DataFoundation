# 设备维保测试数据生成器

17 §6.1–§6.2、《10》§5.1 的「设备维保」数据集。单一 DuckDB SQL 生成,不读系统时钟,同一种子两次生成
逐字节相同;产出不进 git(`server/tests/.data/` 已在 `.gitignore`),只提交生成器、冻结词典与校验和。

## 用法

```sh
python3 server/tests/fixtures/maintenance/generate.py --profile eval            # 产出到 server/tests/.data/eval/
python3 server/tests/fixtures/maintenance/generate.py --profile s10k --verify   # 并对 expected/s10k.sha256 校验
python3 server/tests/fixtures/maintenance/generate.py --profile eval --load pg,mysql,mssql,stub
python3 server/tests/fixtures/maintenance/generate.py --profile eval --seed 20261217 --tenant T2 --load pg
```

### 输出目录保全

`--out` 请选专用的新目录或空目录，使用不经符号链接、没有 `..` 上级段的路径。已有目录只有在全部路径和文件内容与某个原冻结档的清单完全一致时，
才允许同档或跨档重跑；清理范围仅限这批已证明归属的旧产物，不会递归清理不明文件。
混入无关文件、原产物被改动或缺失、目录来源无法确认时，命令在生成、写校验基准和装载之前拒绝，
返回 1 并提示「请使用新空目录」。原目录保留，不提供 `--force` 绕过。

任何已有的非空 `stub/`，即使含同名 `extend-t1.json`，也会保全并拒绝重用；需要再次生成或装载时请换新空目录。
T2 或自定义种子的旧目录没有原冻结凭据，同样应换新空目录；在新空目录生成这些数据仍支持。
不要为绕过拒绝或消除不明差异而重写 `expected/`。此保全检查不提供并发写入或崩溃恢复的事务保证。

系统 `python3` 没装 DuckDB 时脚本自己换到 `server/.venv` 的解释器。用例里直接调用:
`generate.generate(档, 种子, 目录, 租户)` 返回清单,`generate.verify(档, 目录)` 返回差异列表,
`loaders.load_all(档, 目录, [去处], 租户, stub_url, dsns)` 装载。

| 档 | 设备 | 工单 | 备件领用 | 读数 | 其他 | 装载去处 | 生成耗时 |
|---|---|---|---|---|---|---|---|
| eval | 120 | 18 000 | 25 000 | 设备 × 天 × 2 指标 ≈ 17 万 | 保养计划 6000、日表 2 年、20 张源库风格表、异常与问题清单 | pg、mysql、mssql、stub | 0.6 s |
| s10k | 1000 | 10 000 | 10 000 | 10 000 | — | pg、mysql、mssql、stub | 0.1 s |
| s1m | 1000 | 10 万 | 10 万 | 100 万 | 日表 2026 年 | pg、mysql、mssql(只 10 万行) | 1 s |
| s10m | 1000 | 100 万 | 100 万 | 1000 万 | — | pg(每表至多 100 万行) | 8 s |

`lake`(DuckLake)去处要 DuckLake 扩展,离线环境没有,由 P1-07 的扩展锁提供;在那之前 `--load lake` 明确报错。

## 产出

- `raw/scada_readings`、`raw/erp_equipment`(带时区时间戳一律 UTC);`dwd/equipment`、`dwd/work_order`、
  `dwd/spare_part_usage`、`dwd/maintenance_plan`;`dws/equipment_daily`;eval 另有 `src/<拼音缩写>`(20 张、
  245 列,约 36% 无注释,含合成手机号、身份证号、卡号、邮箱、姓名、地址)。
- `manifest.json`:档、种子、租户、生成器版本、DuckDB 版本、各表文件 / 行数 / sha256、源库风格表的列注释与敏感标记;
  不含本机路径。
- eval:`anomalies.json`(A01–A20,洞察评测金标准:月份、维度、成员、因子)、`problems.json`(P01–P15,
  质量规则评测金标准:每个问题的被污染行键;P06 是表级新鲜度问题,没有行键)。
- `stub/extend-t1.json`(`--load stub` 时):样例主程序桩的装载块(设备、工单与工单→设备关联、备件、供应商);
  不进校验清单。

## 装载命名

| 去处 | 位置 | 例子 |
|---|---|---|
| PostgreSQL | 模式 `mt_<档>[_t2]`,表 `<层>__<表>` | `mt_eval.raw__scada_readings` |
| MySQL | 测试库里表名前缀 `mt_<档>[_t2]__` | `mt_eval__dwd__work_order` |
| SQL Server | 模式 `mt_<档>[_t2]`,表 `<层>__<表>` | `mt_s10k.dwd__equipment` |
| 样例主程序桩 | 租户 T1 / T2 的 `equipment`、`work_order`、`spare_part`、`supplier` | 记录 id = `stable_id(租户, 对象, 业务键)` |

每次装载先删后建;源库风格表的表注释与列注释写进库(PG `COMMENT`、MySQL `COMMENT`、SQL Server `MS_Description`)。
MySQL、SQL Server 的时间戳列不带时区,存 UTC。

## 改词典或生成逻辑之后

产出变了,`expected/` 必须同一次提交更新:对四档各跑一次 `--write-expected`,并在提交说明里写原因。
`--write-expected`、`--verify` 只接受缺省种子与 T1。

## 【假设】

- 工单、领用、读数截至 2026-12-15(「今天」2026-12-16 的前一天);《10》§5.1 写到 2026-12-31,未来日期的报修
  不合常理。日表与保养计划仍铺到 2026-12-31(计划可以在未来,日表从今天起运行时长为空)。
- 业务时区 Asia/Shanghai(UTC+8),`dwd` 的无时区时间戳是本地时间,带时区的列是 UTC。
- 合成身份证号出生年 1901–1910、校验位正确;卡号前缀 6299 的虚构段并过 Luhn;邮箱用 RFC 2606 保留域名(17 §6.1【假设 B12】)。
