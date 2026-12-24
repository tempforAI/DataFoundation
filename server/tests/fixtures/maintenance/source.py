"""源库风格表(《10》§5.1「拼音缩写列名、无注释列、英文缩写、业务黑话」;17 §6.1 合成敏感值)。

表结构在冻结词典 `dictionaries/source_tables.json`,这里把每列的「生成方式」翻成 DuckDB 表达式。
生成方式(`种类:参数`,可加 `?p` 表示按比例 p 置空):

  seq:前缀:宽度        前缀 + 补零行号
  ref:表.列[:unique|:same]   取核心表(或前面已生成的源库表)里的值;unique = 去重排序后按行号逐个取,
                       same = 按该表主键排序后取同一行(与 unique 列对齐)
  dict:词典.键[.字段][:same] 取冻结词典里的值
  pick:a|b|c           在给出的值里取;没给值时取通用备注
  int:lo:hi  dec:lo:hi:小数位  date:起:止  ts:起:止  bool:为真比例
  phone  idcard  card  email  name  addr   合成敏感值

合成敏感值:手机号 = 号段 + 9 位;身份证号 18 位,出生日期落在 1901–1910 年(17 §6.1【假设 B12】),
第 18 位按 GB 11643 加权校验;卡号 16 位,按 Luhn 算校验位;邮箱只用 RFC 2606 保留域名。
"""

# SQL 全由冻结词典与档参数拼成(不接外部输入),参数化不了表名与列名,故整文件放开 S608。
# ruff: noqa: S608

from __future__ import annotations

from typing import Any

import duckdb

from tests.fixtures.maintenance.core import lit, load_dict

ID_WEIGHTS = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
REMARKS = ["已处理", "待跟进", "见附件", "电话沟通", "按惯例"]
STREETS = ["建设路", "人民路", "解放路", "中山路", "和平路", "迎宾大道"]
ORDER_KEYS = {
    "equipment": "equipment_code",
    "work_order": "order_id",
    "spare_part_usage": "usage_id",
    "maintenance_plan": "plan_id",
}
SENSITIVE_KINDS = {"phone", "idcard", "card", "email", "name", "addr"}


def install_macros(con: duckdb.DuckDBPyConnection) -> None:
    """身份证校验位与 Luhn 校验位(对拍见 tests/fixtures/test_maintenance_generator.py)。"""
    con.execute(f"""
        CREATE OR REPLACE MACRO id_check(s) AS substr('10X98765432', ((list_sum(list_transform(
            range(17), lambda k: substr(s, k + 1, 1)::INTEGER * {lit(ID_WEIGHTS)}[k + 1])) % 11)
            ::BIGINT + 1), 1)
    """)
    con.execute("""
        CREATE OR REPLACE MACRO luhn_check(s) AS ((10 - list_sum(list_transform(range(15),
            lambda k: CASE WHEN k % 2 = 0
                THEN (substr(s, 15 - k, 1)::INTEGER * 2) - CASE WHEN substr(s, 15 - k, 1)::INTEGER
                     * 2 > 9 THEN 9 ELSE 0 END
                ELSE substr(s, 15 - k, 1)::INTEGER END)) % 10) % 10)::VARCHAR
    """)


class SourceTables:
    def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
        self.con = con
        self.spec = load_dict("source_tables")
        self.ident = load_dict("identity")
        self.names = load_dict("names")
        self.cities = [s["city"] for s in load_dict("parts")["suppliers"]]
        install_macros(con)

    def build(self) -> list[dict[str, Any]]:
        """建全部表(DuckDB 表名 `src_<表名>`);返回给 manifest 与装载用的表结构说明。"""
        out = []
        for table in self.spec["tables"]:
            self._table(table)
            out.append(
                {
                    "name": table["name"],
                    "comment": table.get("comment"),
                    "columns": [
                        {
                            "name": c[0],
                            "comment": c[2] if len(c) > 2 else None,
                            "sensitive": c[1].split("?")[0].split(":")[0] in SENSITIVE_KINDS,
                        }
                        for c in table["columns"]
                    ],
                }
            )
        return out

    def _table(self, table: dict[str, Any]) -> None:
        name = table["name"]
        refs: dict[str, str] = {}
        cols = []
        for col in table["columns"]:
            expr = self._column(name, col[0], col[1], refs)
            cols.append(f"{expr} AS {col[0]}")
        joins = "".join(f", ({sql}) AS {alias}" for sql, alias in refs.items())
        self.con.execute(f"""
            CREATE TABLE src_{name} AS
            SELECT i AS _idx, {", ".join(cols)}
            FROM range({int(table["rows"])}) t(i){joins}
            ORDER BY i
        """)

    def _column(self, table: str, col: str, spec: str, refs: dict[str, str]) -> str:
        null_rate = None
        if "?" in spec:
            spec, rate = spec.rsplit("?", 1)
            null_rate = float(rate)
        kind, _, arg = spec.partition(":")
        expr = self._expr(table, col, kind, arg, refs)
        if null_rate:
            cond = f"u({lit(table)}, {lit(col + '#null')}, i) < {null_rate}"
            return f"CASE WHEN {cond} THEN NULL ELSE {expr} END"
        return expr

    def _pick(self, table: str, col: str, values: list[Any], tag: str = "") -> str:
        return f"{lit(values)}[pk({lit(table)}, {lit(col + tag)}, i, {len(values)}) + 1]"

    def _expr(self, t: str, c: str, kind: str, arg: str, refs: dict[str, str]) -> str:
        u = f"u({lit(t)}, {lit(c)}, i)"
        if kind == "seq":
            prefix, width = arg.split(":")
            return f"{lit(prefix)} || lpad((i + 1)::VARCHAR, {int(width)}, '0')"
        if kind == "ref":
            return self._ref(t, c, arg, refs)
        if kind == "dict":
            path, _, mode = arg.partition(":")
            values = _dict_values(path)
            if mode == "same":
                return f"{lit(values)}[i % {len(values)} + 1]"
            return self._pick(t, c, values)
        if kind == "pick":
            values = [v for v in arg.split("|") if v] or REMARKS
            return self._pick(t, c, values)
        if kind == "int":
            ilo, ihi = (int(x) for x in arg.split(":"))
            return f"({ilo} + pk({lit(t)}, {lit(c)}, i, {ihi - ilo + 1}))::INTEGER"
        if kind == "dec":
            lo_s, hi_s, scale_s = arg.split(":")
            lo, hi, scale = float(lo_s), float(hi_s), int(scale_s)
            return f"round({lo} + {hi - lo} * {u}, {scale})::DECIMAL(18, {scale})"
        if kind == "date":
            first, last = arg.split(":")
            return (
                f"DATE {lit(first)} + pk({lit(t)}, {lit(c)}, i, "
                f"(DATE {lit(last)} - DATE {lit(first)}) + 1)::INTEGER"
            )
        if kind == "ts":
            first, last = arg.split(":")
            span = f"date_diff('second', TIMESTAMP {lit(first)}, TIMESTAMP {lit(last)})"
            return f"TIMESTAMP {lit(first)} + to_seconds(pk({lit(t)}, {lit(c)}, i, {span}))"
        if kind == "bool":
            return f"({u} < {float(arg)})"
        return self._sensitive(t, c, kind)

    def _ref(self, t: str, c: str, arg: str, refs: dict[str, str]) -> str:
        path, _, mode = arg.partition(":")
        src, col = path.split(".")
        table = src if src in ORDER_KEYS else f"src_{src}"
        order = ORDER_KEYS.get(src, "_idx")
        if mode == "same":
            sql = f"SELECT list({col} ORDER BY {order}) AS l FROM {table}"
        else:
            sql = (
                f"SELECT list(DISTINCT {col} ORDER BY {col}) AS l FROM {table} "
                f"WHERE {col} IS NOT NULL"
            )
        alias = refs.setdefault(sql, f"r{len(refs)}")
        if mode in ("same", "unique"):
            return f"{alias}.l[i % len({alias}.l) + 1]"
        return f"{alias}.l[pk({lit(t)}, {lit(c)}, i, len({alias}.l)) + 1]"

    def _sensitive(self, t: str, c: str, kind: str) -> str:
        p = f"{lit(t)}, {lit(c)}"
        if kind == "phone":
            pre = self._pick(t, c, self.ident["phone_prefixes"], "#pre")
            return f"{pre} || lpad(pk({p}, i, 1000000000)::VARCHAR, 9, '0')"
        if kind == "idcard":
            region = self._pick(t, c, self.ident["id_regions"], "#reg")
            birth = (
                f"strftime(DATE {lit(self.ident['id_birth_from'])} + "
                f"pk({lit(t)}, {lit(c + '#b')}, i, {int(self.ident['id_birth_days'])})::INTEGER, "
                "'%Y%m%d')"
            )
            base = f"({region} || {birth} || lpad(pk({p}, i, 1000)::VARCHAR, 3, '0'))"
            return f"({base} || id_check({base}))"
        if kind == "card":
            prefix = lit(self.ident["card_prefix"])
            base = f"({prefix} || lpad(pk({p}, i, 100000000000)::VARCHAR, 11, '0'))"
            return f"({base} || luhn_check({base}))"
        if kind == "email":
            dom = self._pick(t, c, self.ident["email_domains"], "#dom")
            return f"'user' || lpad(pk({p}, i, 1000000)::VARCHAR, 6, '0') || '@' || {dom}"
        if kind == "name":
            sur = self._pick(t, c, self.names["surnames"], "#s")
            g1 = self._pick(t, c, self.names["given"], "#g1")
            g2 = self._pick(t, c, self.names["given"], "#g2")
            return f"{sur} || {g1} || CASE WHEN u({p}, i) < 0.6 THEN {g2} ELSE '' END"
        if kind == "addr":
            city = self._pick(t, c, self.cities, "#c")
            street = self._pick(t, c, STREETS, "#st")
            return f"{city} || '市' || {street} || (1 + pk({p}, i, 300))::VARCHAR || '号'"
        raise ValueError(f"不认识的生成方式 {kind!r}({t}.{c})")


def _dict_values(path: str) -> list[Any]:
    parts = path.split(".")
    node: Any = load_dict(parts[0])
    for key in parts[1:]:
        if isinstance(node, list):
            node = [item[key] for item in node]
        else:
            node = node[key]
    if not isinstance(node, list):
        raise ValueError(f"词典路径 {path} 不是列表")
    return node
