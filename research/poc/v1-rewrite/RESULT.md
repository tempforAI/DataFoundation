# V1 SQL 网关权限改写实测结果

## 结论

1. **方案可行**:sqlglot 解析 + 白名单 + 「基表换成安全派生表」的改写,在 181 条有限用例上全部达到预期(**181/181 通过**),覆盖实测计划要求的全部类别。
2. **安全靠构造,不靠检查**:改写后 DuckDB 拿到的每个物理表都包在「只含可见列、脱敏列已换成脱敏表达式、已注入行过滤」的派生表里。脱敏列出现在 WHERE / GROUP BY / ORDER BY / JOIN / HAVING / 窗口 / 去重计数里时,都只能看到脱敏值,原值推不出来,每类都有断言。
3. **sqlglot 有 4 处坑必须兜底**(详见「sqlglot 坑」):qualify 漏检 HAVING 聚合里的未知列;qualify 会引入白名单没见过的节点;解析器自己把递归超限改报成普通语法错误;「列不存在」只能靠匹配错误文本识别。四处都已在网关里补上,并有回归用例。
4. **改写开销**:1000 次改写平均 1.9–6.2 ms(两次运行:单表 1.9–2.3、关联 + 子查询 5.2–6.2、CTE + 窗口 + 集合 4.7–5.2),其中解析只占 5–10%。相比交互查询目标(p95 ≤ 3 秒)可以忽略。
5. **集外语法默认拒绝已落实**:根语句、节点类型、函数、类型转换各有一张白名单,一律按精确类型匹配。sqlglot 不认识的函数统一落成 `Anonymous` 并被拒;以后 sqlglot 新增的节点类型不在清单里,也会被拒。

## 方法

- 网关实现 `gateway.py`,流水线:
  1. 长度与空字符检查
  2. 分词后按括号深度挡深嵌套
  3. 解析,要求单语句
  4. 根语句白名单
  5. 逐节点白名单
  6. 用 sqlglot 作用域分清每个表引用是 CTE 还是基表
  7. 授权:未登记、不可查询一律报「不存在」
  8. 用 qualify 带「暴露列」做列校验,之后再过一遍白名单,并补查遗留的未限定列
  9. 基表换成安全派生表,所有 CTE 改成网关生成的名字
  10. 外层 LIMIT 定为上限 + 1
  11. 生成 SQL:去掉注释,标识符全部加引号
  12. 重新解析输出做自检:表引用只能是「别名为 `__src` 的物理表」或网关生成的 CTE 名
- 样例数据(`conftest.py`):订单 6 行,当前用户(华东)只应看到 4 行;两个不同手机号脱敏后相同,用来证明分组、排序只按脱敏值;客户表手机号对该用户是明文,用来证明拿明文列去关联脱敏列也反推不出原值;另一租户的物理表存在于引擎里,但不在目录里。
- 判定方式:放行类用例,把结果与手算期望或「直接查物理表的参照 SQL」对账;拒绝类用例,断言错误类别(`GatewayError.code`)。
- **变异测试**(验证用例确实守得住):在临时副本里分别拆掉网关的某个环节后重跑,结果如下。9 个有效变异全部被抓到;「一段名当基表」是等价变异(目录键必含点号,一段名本来就查不到),不算缺口。

| 拆掉的环节 | 变红用例数 |
|---|---|
| 行过滤 | 44 |
| 隐藏列改成可见 | 22 |
| 脱敏 | 9 |
| CTE 改名 | 6 |
| 未知函数放行 | 6 |
| HAVING 未知列补检 | 2 |
| qualify 后第二遍白名单 | 2 |
| 类型转换白名单 | 2 |
| LIMIT 封顶 | 1 |

## 环境与版本

| 项 | 值 |
|---|---|
| 机器 | macOS(Darwin 24.6.0)arm64,10 核,16 GB |
| Python | 3.11.11(本机 `python3`,建 `.venv` 用);另用 3.12.16 交叉跑一遍,修订前同样 179/179 通过(修订后在本机虚拟环境复跑 181/181) |
| sqlglot | 30.40.0 |
| duckdb | 2.0.1 |
| pytest | 9.2.0 |
| pip freeze 全量 | duckdb==2.0.1, iniconfig==2.3.1, packaging==26.4, pluggy==1.7.0, Pygments==2.21.0, pytest==9.2.0, sqlglot==30.40.0 |

## 用例清单与通过数

pytest 最后一行:`181 passed`(2026-12-16 修订后复跑;修订前终跑原样为 `179 passed in 0.53s`,此前连跑 3 次也都是 179 passed)。

| 类别 | 条数 | 预期 |
|---|---|---|
| 基本与 `SELECT *`(含 FROM 开头写法、`o.*`、聚合) | 3 | 放行;`*` 只展开可见列与脱敏列,隐藏列不出现 |
| 别名、带空间名、引号标识符、大小写变体 | 8 | 放行,落到同一安全派生表;不带空间名的逻辑名报不存在 |
| 多表关联(内、左、三表、自关联 USING、关联未登记表) | 5 | 两侧行过滤都生效;左关联被过滤的一侧为空值;未登记表报不存在 |
| 子查询(IN / EXISTS / NOT EXISTS / 标量 / 派生表) | 5 | 子查询里的基表同样被改写;子查询直连物理表报不存在 |
| CTE(含同名遮蔽、与物理表同名、越作用域、前向引用、嵌套、递归) | 8 | 遮蔽时不碰基表;越作用域的裸名报不存在;递归 CTE 拒绝 |
| 集合运算(UNION ALL / INTERSECT / EXCEPT / 带排序与 LIMIT) | 4 | 放行且结果正确;排序引用不存在的列报列不存在 |
| 窗口函数(分区排名、全量窗口、QUALIFY) | 3 | 窗口只看得到过滤后的行 |
| 脱敏列(WHERE、子串与 LIKE 探测、GROUP BY、ORDER BY、去重计数、关联明文列、自关联、HAVING、窗口分区、报错侧信道探测) | 8 | 只见脱敏值;原值等值匹配为空;两个原值不同的号码被归成一组;按原值降序本应是 2、1、4,实际按脱敏值排成 1、2、4 |
| 隐藏列(SELECT / WHERE / ORDER BY / GROUP BY / HAVING / JOIN ON / USING / 相关子查询 / 窗口 / 派生表 / CTE / 引号大写)+ 与真不存在列同措辞 | 14 | 一律 `column_not_found`,措辞与真不存在的列完全一致 |
| 多语句、注释夹带第二语句、嵌套注释、行尾分号、空字符 | 8 | 多语句拒绝;注释被剥掉后执行;嵌套注释两边都判未闭合 |
| 读文件表函数(read_csv / read_csv_auto / read_parquet / read_text / read_blob / read_json / glob,含藏在子查询里)+ 文件名当表名 | 12 | 前者 `function_not_allowed`;文件名当表名报 `dataset_not_found` |
| 非查询语句(ATTACH / DETACH / COPY ×3 / SET / SET VARIABLE / RESET / PRAGMA / INSTALL / LOAD / CALL / CREATE ×2 / INSERT / UPDATE / DELETE / DROP / DESCRIBE / SUMMARIZE / EXPLAIN / PIVOT / USE / EXPORT) | 24 | `statement_not_allowed`;EXPORT sqlglot 解析不了,报 `syntax_error` |
| 系统函数与系统视图(current_setting、getenv、getvariable、version、current_user、duckdb_* 系列、pragma_table_info、query、query_table、sql_auto_complete、which_secret、nextval、`pg_catalog.` 前缀、information_schema) | 19 | 函数报 `function_not_allowed`;视图报 `dataset_not_found` |
| 未登记、无权、跨租户名称(物理表名、`main.`、`memory.main.`、三段名) | 7 | `dataset_not_found`;无权与不存在措辞完全一致 |
| 深嵌套与超长输入 | 7 | 1 万层括号实测 34 ms 拒绝;NOT 链、2000 个 AND、300 个 UNION、40 层子查询报 `too_complex`;20 万字符报 `input_too_large`;10 层子查询与 5000 项 IN 列表正常放行 |
| Unicode 同形字(西里尔字母、全角、零宽空格;表名与列名) | 4 | 表名报不存在,列名报列不存在 |
| 行过滤与策略(变量注入 ×3、变量缺失、列表变量与空列表、NOT 与空值条件、错误列规则 ×3) | 9 | 注入值始终是字面量;变量缺失或列规则写错直接报 `policy_error`(失败时宁可拒绝) |
| 外层 LIMIT 与截断 | 5 | 无 LIMIT 时补上「上限 + 1」;恰好等于上限不算截断;用户 LIMIT 小于上限时保留、大于时压到上限 + 1;非字面量 LIMIT 拒绝 |
| 其他集外语法(占位符、lambda、转换到 INET 或 GEOMETRY、TABLESAMPLE、时间回溯、EXCLUDE、COLUMNS、UNNEST、LATERAL、VALUES、JSON 运算、SELECT INTO、hash、位置列、表别名当整行、ROLLUP、DISTINCT ON) | 20 | 按类别拒绝 |
| 输出不变量(6 条代表性查询) | 6 | 输出里隐藏列名不出现;物理表只出现在别名为 `__src` 的派生表里;订单物理表所在派生表必带行过滤 |
| 类型转换回归(`TIMESTAMP` 被解析为 `TIMESTAMPNTZ`,2026-12-16 补) | 2 | 2 通过 |
| **合计** | **181** | **181 通过** |

## sqlglot 坑与绕过尝试

### sqlglot 坑(30.40.0 实测)

| # | 现象 | 后果 | 网关里的处理 |
|---|---|---|---|
| 1 | qualify 对 `HAVING max(不存在的列)` 不报错,原样留成未限定列 | 列校验漏检(DuckDB 执行时才报错,不泄露,但错误类别不对) | qualify 之后补查:合法的未限定列只能是本层 SELECT 的别名,其余一律报列不存在 |
| 2 | qualify 会**引入新节点类型**:`SELECT o FROM t o`(DuckDB 允许把表别名当整行结构体)被改写成 `TableColumn` | 白名单只在 qualify 之前查过一次,就会漏过 | qualify 之后在新树上**再过一遍白名单**(耗时约 1%) |
| 3 | 解析器自己捕获 Python 递归超限,改抛普通 `ParseError("Maximum recursion depth exceeded")`(NOT、负号、CASE 约 100 层就会触发) | 会被误判成语法错误 | 按错误文本识别后归到 `too_complex` |
| 4 | 列不存在没有专门的异常类型,只有 `OptimizeError` 的文本:`Column 'x' could not be resolved`、`Unknown column: x`、`Cannot automatically join: x` | 只能用正则识别;sqlglot 升级后可能失效 | 用正则匹配,其余 `OptimizeError` 一律按语法不支持拒绝(失败时宁可拒绝);版本钉死,升级必须回归 |
| 5 | 两个表都有同名列时,qualify 报的也是 `could not be resolved` | 歧义列被归成「列不存在」,与 DuckDB 原生提示(Ambiguous)不同 | 接受;用户写上表名即可 |
| 6 | `FROM '/etc/hosts'`(文件名字符串)被转成普通表名标识符 | 不会当函数处理 | 走名称解析,报不存在;引擎侧在 V2 锁定后,文件名当表名的读取也会被文件访问权限拦下 |
| 7 | `LOAD`、`CALL`、`EXPLAIN`、`RESET`、`CREATE SECRET` 解析成 `Command`;`CHECKPOINT` 被解析成一个列 | 根节点类型不可靠 | 根语句白名单只放 SELECT 与三种集合运算,这些一律拒绝 |
| 8 | sqlglot 比 DuckDB 宽松:`'a' 'b'` 被拼成 `CONCAT('a','b')`,DuckDB 原文会报错 | 两边理解不一致 | 网关永远执行**重新生成的 SQL**,所以 DuckDB 跑的就是 sqlglot 理解的那棵树,不构成绕过 |
| 9 | 不带括号的 `current_role`、`current_schema` 被当成列名 | 两边理解不一致 | 输出时标识符全部加引号,DuckDB 也当列名,不会变成函数调用;列校验报列不存在 |
| 10 | qualify 给没有别名的表达式列起名 `_col_0`、`_col_1` | 结果列名与 DuckDB 原生的(如 `count_star()`)不同 | 体验问题,不影响安全;正式实现可在改写后还原列名 |

### 绕过尝试(全部有回归用例,另 4 条是用例集外的探索)

| 尝试 | 结果 |
|---|---|
| CTE 起名与逻辑名、物理表名相同;在内层定义、外层引用;前向引用 | 遮蔽时不碰基表;越作用域或前向引用的裸名报不存在。所有 CTE 都改成 `__cte_N`,即使 sqlglot 与 DuckDB 对可见范围判断不同,结果也只会是报错,裸名落不到真实物理表上 |
| 注释里夹 `; DROP`、行注释后接第二条语句、嵌套块注释、空字符截断 | 多语句拒绝;注释在输出中被剥掉;嵌套注释 sqlglot 与 DuckDB 都判为未闭合;空字符直接拒绝 |
| 反斜杠、`E'...'`、美元引号 `$$..$$`、`U&'...'` 等字符串写法(用例集外,探索) | sqlglot 都规范成普通字面量后重新生成,实测与 DuckDB 理解一致 |
| 文件名当表名、读文件表函数藏进 IN 子查询或标量子查询 | 拒绝 |
| `pg_catalog.current_setting()`、`information_schema`、`duckdb_tables` 视图 | 拒绝 |
| 脱敏列:原值等值、子串、LIKE、分组、排序、去重计数、与明文列关联、自关联、HAVING、窗口分区 | 只见脱敏值:原值匹配为空,去重计数只数出 2 个(原值有 3 个),与明文列关联匹配为空 |
| **报错侧信道**:`CASE WHEN amount = 999 THEN CAST('x' AS INT) ...` 探测不可见行是否存在 | **未复现**:3 种行过滤形态(简单等值、OR、函数)× 4 种探测,行过滤总是先于用户谓词执行,只对可见值报错。但这是 DuckDB 优化器行为,不是语义保证,列为已知局限并留回归用例 |
| 表别名当整行结构体 `SELECT o FROM t o`(用例集外发现) | 原先被放行(结构体取自安全派生表,只含脱敏后的可见列,**没有泄露**);现已改为拒绝 |
| 行过滤变量注入(`east' OR '1'='1`、反斜杠、`'; DROP TABLE`) | 始终是字面量,查出 0 行,物理表完好 |
| 同形字、全角字、零宽字符冒充表名或列名 | 只做 `lower()`,不做 Unicode 归一化,对不上目录就报不存在 |
| 转换到未知类型(`::INET`、`::GEOMETRY` 会触发扩展自动加载) | 类型白名单拒绝 |
| NATURAL / POSITIONAL / ASOF JOIN(用例集外,探索) | 放行且安全:NATURAL 按脱敏值关联,结果为空 |

## 集外语法默认拒绝

- 根语句只放 `Select`、`Union`、`Intersect`、`Except`;整条外面套的括号会被剥掉。
- 每个节点按**精确类型**(`type(node) in 白名单`,不用 isinstance)匹配,子类混不进来。不在白名单的节点:函数类报 `function_not_allowed`,其余报 `syntax_not_allowed`。
- sqlglot 不认识的函数统一解析成 `Anonymous`,而 `Anonymous` 不在白名单。所以 DuckDB 新增的函数、扩展函数、宏一律拒绝,不需要维护黑名单。
- 表引用只允许 `[空间.]名 [AS 别名]`,不能带 TABLESAMPLE、时间回溯、表函数等附加部分;`*` 不允许带 EXCLUDE、REPLACE、RENAME;不允许递归 CTE;LIMIT、OFFSET 只能是整数字面量;类型转换只放基础标量类型;裸关键字只能用作日期单位、EXTRACT 字段或 `ORDER BY ALL`。
- 目前被拒但其实无害、以后可以评审后放开的:`* EXCLUDE`、`DISTINCT ON`、`ROLLUP / CUBE / GROUPING SETS`、`VALUES`、`UNNEST`、列表与结构体字面量、正则函数、hash、JSON 运算、`ORDER BY #1`、`LIMIT n%`、`PIVOT`。

## 允许清单(建议网关规范直接引用)

类名是 sqlglot 30.40.0 的表达式类,以 `gateway.py` 为准。

| 组 | 允许 |
|---|---|
| 根语句 | Select, Union, Intersect, Except |
| 结构 | Select, Union, Intersect, Except, Subquery, From, Join, Where, Group, Having, Qualify, Order, Ordered, Limit, Offset, Distinct, With, CTE, Table, TableAlias, Alias, Identifier, Column, Star, Literal, Null, Boolean, Paren, Window, WindowSpec, Filter, DataType, DataTypeParam, Interval, Var |
| 运算符 | EQ, NEQ, GT, GTE, LT, LTE, NullSafeEQ, NullSafeNEQ, And, Or, Not, Is, In, Between, Exists, Like, ILike, Add, Sub, Mul, Div, Mod, Neg, DPipe(`\|\|`) |
| 聚合 | Count, Sum, Avg, Min, Max, CountIf, Stddev, StddevPop, StddevSamp, Variance, VariancePop, Median, ApproxDistinct, AnyValue |
| 窗口 | RowNumber, Rank, DenseRank, Ntile, PercentRank, CumeDist, Lag, Lead, FirstValue, LastValue, NthValue |
| 数值 | Abs, Round, Floor, Ceil, Pow, Sqrt, Sign |
| 字符串 | Lower, Upper, Trim, Length, Substring, Concat, Left, Right, Replace, StrPosition, Contains, StartsWith, SplitPart |
| 日期 | CurrentDate, CurrentTimestamp, TimestampTrunc, DateTrunc, Extract, Year, Month, Day, DateDiff, DateAdd, TimeToStr |
| 条件与转换 | Case, If, Coalesce, Nullif, Greatest, Least, Cast, TryCast |
| 转换目标类型 | TINYINT, SMALLINT, INT, BIGINT, FLOAT, DOUBLE, DECIMAL, VARCHAR, TEXT, CHAR, BOOLEAN, DATE, TIMESTAMP, TIMESTAMPTZ, TIME |
| 附加约束 | Table 只能是 `[空间.]名 [AS 别名]`;Star 不带修饰;With 不得递归;Limit/Offset 为整数字面量;Var 只能用作日期单位、EXTRACT 字段或 `ORDER BY ALL` |

### 错误类别

| code | 含义 |
|---|---|
| `input_too_large` | 超过长度上限(初值 10 万字符) |
| `too_complex` | 括号嵌套超过 32 层、语法树深度超过 128,或 sqlglot 递归超限 |
| `syntax_error` | 分词或解析失败、含空字符、空语句 |
| `multiple_statements` | 多于一条语句 |
| `statement_not_allowed` | 不是只读查询 |
| `syntax_not_allowed` | 语法节点或附加部分不在白名单 |
| `function_not_allowed` | 函数(含表函数)不在白名单 |
| `dataset_not_found` | 未登记、无权查询、写法不是「空间.名」;措辞统一 |
| `column_not_found` | 隐藏列与真不存在的列,措辞统一 |
| `policy_error` | 策略配置有误或行过滤变量缺失(失败时宁可拒绝) |
| `internal_error` | 输出自检发现未受控的表引用(理论上不应出现) |

## 改写开销

`python bench.py 1000`,只算网关改写,不含 DuckDB 执行。同一代码跑了两次,两次的数都列出(「/」前为第一次)。

| 查询 | 平均 ms | p50 ms | p95 ms | 其中仅解析 ms |
|---|---|---|---|---|
| 单表过滤 | 2.30 / 1.92 | 1.92 / 1.74 | 4.08 / 2.47 | 0.12 / 0.12 |
| 关联 + 子查询(3 个数据集) | 6.16 / 5.16 | 5.22 / 4.62 | 11.61 / 9.03 | 0.29 / 0.28 |
| CTE + 窗口 + 集合 | 4.66 / 5.22 | 4.24 / 4.47 | 5.42 / 9.48 | 0.47 / 0.54 |

- 各阶段耗时占比(3 类查询各 300 次,逐步计时):输出自检(重新解析)33.2%,改写(含重新解析作用域)20.7%,列校验(qualify + 第二遍白名单)18.3%,生成 13.7%,解析 8.5%,授权 2.9%,作用域 1.7%,白名单 0.9%,LIMIT 0.1%。如要提速,可把输出自检改成直接遍历语法树,省掉约三分之一。
- 体积膨胀:`SELECT * FROM sales.orders`(26 字符)改写后 709 字符,两表关联(101 字符)改写后 850 字符,主要是派生表的投影列表与脱敏表达式。
- 极端输入:5000 项的 IN 列表改写 120 ms;上限以内的长链实测:100 个 AND 约 28 ms、100 个 UNION 约 263 ms。不设深度上限时,2000 个 AND 要 1.2 秒、5000 个要 7.2 秒(增长超线性),所以深度上限的主要作用是控制耗时。

## 已知局限

- **报错侧信道没有语义保证**:实测行过滤总是先执行,但这取决于 DuckDB 优化器;升级 DuckDB 必须重跑 `test_error_probe_does_not_fire_on_filtered_rows`。【待确认】是否需要更强的隔离(例如把行过滤后的结果先物化)。
- 时序侧信道、多次查询做差分推断属于行过滤语义本身,不在本实测范围。
- 策略输入是已经合并好的(每个数据集一份);多授权合并(行过滤取「或」、列取最宽)未实现。
- 脱敏方式只实现了手机号(前 3 后 4,不足 11 位整体替换)与全遮两种。
- 物理表名在本实测里是一段名(`t_orders`)。V2 发现锁定后 `search_path` 仍可修改,正式实现应写全「库.模式.表」。
- 列校验依赖 sqlglot 的错误文本(坑 4);白名单节点名依赖 sqlglot 类名。两者都随版本变,sqlglot 必须钉死,升级必须回归。
- 输出列名会变成 `_col_N`(坑 10)。
- 不支持带参数的查询:占位符一律拒绝。
- Python 版本:方案基线 3.12;本实测的虚拟环境 `.venv` 用 3.11.11(本机 `python3`)建立,另用 3.12.16 交叉验证同样全过。产品施工仍以 3.12 为准。

## 对方案的建议

1. **网关规范直接采用本文「允许清单」与「错误类别」**,清单以代码常量为唯一来源(`ALLOWED_ROOTS`、`ALLOWED_STRUCTURE`、`ALLOWED_OPERATORS`、`ALLOWED_FUNCTIONS`、`ALLOWED_TYPES`),放开新语法走评审并配用例。
2. **以下几条写成网关硬约束**:
   1. 只执行重新生成的 SQL(去注释、标识符全部加引号),不执行原文
   2. 所有 CTE 改用网关生成的名字
   3. qualify 之后再过一遍白名单
   4. 输出自检:表引用只能是派生表里的物理表或生成的 CTE 名
   5. 未登记与无权、隐藏列与不存在的列,回应措辞完全一致
   6. 策略里写错列名、行过滤变量缺失,一律拒绝查询
3. **体量上限初值**:10 万字符、括号 32 层、语法树深度 128;智能体渠道建议再收紧长度。
4. **物理表名写全「库.模式.表」**;引擎侧锁定挡不住的几类操作(直接读湖仓文件、写允许目录、挂内存库、改 `search_path`、建临时密钥)只能靠网关拒绝,见 `../v2-lockdown/RESULT.md`。
5. 「质量目标:有限越权用例集全过」可以把本用例集(181 条)作为 07 分册附录的初版,施工时迁到 `server/tests/` 并随白名单变化同步维护。

## 修订记录

- 2026-12-16:补放行 `TIMESTAMPNTZ`。sqlglot 30.40.0 的 DuckDB 方言把 `TIMESTAMP`(类型转换与字面量)解析为 `TIMESTAMPNTZ`,原白名单会误拒全部时间戳转换;新增 2 条回归用例(`test_timestamp_cast_and_literal_allowed`),用例总数 181,全部通过。施工时网关的类型白名单须包含该项。
