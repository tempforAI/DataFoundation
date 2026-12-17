"""设备维保数据集的核心表(17 §6.1;《10》§5.1;《08》§7.7;《09》§3.5)。

全部用 DuckDB SQL 生成:行号来自 `range()`,随机量一律是 `hash(种子, 表, 列, 行号)` 派生
(17 §6.2「按表名 + 行号做哈希,行与行互不依赖」)。不读系统时钟:「今天」固定为 2026-12-16。
内部辅助列以下划线开头,导出时去掉。

表名与列名:原始层按《08》§7.7(`raw.erp_equipment`、`raw.scada_readings`),明细与汇总层按
《09》§3.5、《10》§5.1(`dwd.equipment`、`dwd.work_order`、`dws.equipment_daily`、
`dwd.maintenance_plan`、`dwd.spare_part_usage`)。
"""

# SQL 全由冻结词典与档参数拼成(不接外部输入),参数化不了表名与列名,故整文件放开 S608。
# ruff: noqa: S608

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

import duckdb

TODAY = "2026-12-16"  # 《10》§5.2 评测题的 today
PERIOD_START = "2025-01-01"
# 工单、领用、读数截至「今天」前一刻:【假设】《10》§5.1 写工单到 2026-12-31,未来日期的报修不合常理,
# 这里取到 2026-12-15 为止;日表与保养计划仍按 2025-01-01 至 2026-12-31(计划可以在未来)。
EVENT_SECONDS = 714 * 86400  # 2025-01-01 00:00 至 2026-12-16 00:00(本地时间)
UTC_OFFSET_HOURS = 8  # 业务时区 Asia/Shanghai,无夏令时
DICT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dictionaries")


@dataclass(frozen=True)
class Profile:
    """一个规模档(17 §6.1 表)。0 表示该档不产出这张表。"""

    name: str
    equipment: int
    work_orders: int
    spare_parts: int
    readings: int  # eval 为 0:按「设备 × 天 × 两个指标」铺满
    plans: int
    daily_start: str | None
    daily_days: int
    stub_work_orders: int  # 装进主程序桩的工单条数(17 §6.1「主程序记录」)
    quirks: bool  # 注入评测异常与预置数据问题、产出源库风格表(只有 eval)


PROFILES = {
    "eval": Profile("eval", 120, 18000, 25000, 0, 6000, "2025-01-01", 730, 18000, True),
    "s10k": Profile("s10k", 1000, 10000, 10000, 10000, 0, None, 0, 9000, False),
    "s1m": Profile("s1m", 1000, 100_000, 100_000, 1_000_000, 0, "2026-01-01", 365, 9000, False),
    "s10m": Profile("s10m", 1000, 1_000_000, 1_000_000, 10_000_000, 0, None, 0, 9000, False),
}


def load_dict(name: str) -> dict[str, Any]:
    with open(os.path.join(DICT_DIR, f"{name}.json"), encoding="utf-8") as fh:
        doc: dict[str, Any] = json.load(fh)
    return doc


def lit(value: Any) -> str:
    """Python 值 → SQL 字面量(只用于冻结词典里的值)。"""
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(lit(v) for v in value) + "]"
    raise TypeError(f"不支持的字面量 {value!r}")


class Builder:
    """在一个 DuckDB 连接里按档生成核心表。"""

    def __init__(self, con: duckdb.DuckDBPyConnection, profile: Profile, seed: int) -> None:
        self.con = con
        self.p = profile
        self.seed = seed
        self.plant = load_dict("plant")
        self.parts = load_dict("parts")
        self.names = load_dict("names")
        con.execute("SET TimeZone = 'UTC'")
        con.execute(
            "CREATE OR REPLACE MACRO u(t, c, i) AS "
            f"(hash({seed}, t, c, i) / 18446744073709551616.0)"
        )
        con.execute(
            f"CREATE OR REPLACE MACRO pk(t, c, i, n) AS (hash({seed}, t, c, i) % n)::BIGINT"
        )

    def run(self, sql: str) -> None:
        self.con.execute(sql)

    # ------------------------------------------------------------ 设备

    def equipment(self) -> None:
        cats = [c["name"] for c in self.plant["equipment_categories"]]
        prefixes = [c["model_prefix"] for c in self.plant["equipment_categories"]]
        lines = [x["name"] for x in self.plant["lines"]]
        hours = [float(x["planned_hours"]) for x in self.plant["lines"]]
        shops = self.plant["workshops"]
        self.run(f"""
            CREATE TABLE equipment AS
            WITH b AS (
                SELECT i, pk('eq', 'cat', i, {len(cats)}) AS c, i % {len(lines)} AS l,
                       (i // {len(lines)}) % {len(shops)} AS w
                FROM range({self.p.equipment}) t(i)
            )
            SELECT i AS _idx,
                   'EQ-' || lpad((i + 1)::VARCHAR, 4, '0') AS equipment_code,
                   {lit(cats)}[c + 1] || '-' || lpad((i + 1)::VARCHAR, 4, '0') AS equipment_name,
                   {lit(lines)}[l + 1] AS line,
                   {lit(shops)}[w + 1] AS workshop,
                   {lit(cats)}[c + 1] AS category,
                   {lit(prefixes)}[c + 1] || '-' || (100 * (1 + pk('eq', 'model', i, 9)))::VARCHAR
                       AS model,
                   DATE '2015-01-01' + pk('eq', 'com', i, 3000)::INTEGER AS commissioned_on,
                   {lit(hours)}[l + 1] AS _planned_hours
            FROM b ORDER BY i
        """)
        self.run("""
            CREATE TABLE erp_equipment AS
            SELECT equipment_code, equipment_name AS asset_name, model,
                   'WS-' || right(workshop, 1) AS location_code,
                   commissioned_on - 30 AS purchase_date
            FROM equipment ORDER BY equipment_code
        """)

    # ------------------------------------------------------------ 工单

    def work_orders(self, junior_month: str | None) -> None:
        """维修工单;`junior_month` 当月学徒接单占比升到 75%(《10》§5.1 一次修复率的结构效应)。"""
        tech = self.names["technicians"]
        senior, junior = tech["senior"], tech["junior"]
        share = float(tech["junior_share"])
        rate = tech["first_fix_rate"]
        faults = self.plant["fault_types"]
        types = self.plant["order_types"]
        cut1 = float(types[0]["share"])
        cut2 = cut1 + float(types[1]["share"])
        jcond = f"strftime(reported_at, '%Y-%m') = {lit(junior_month)}" if junior_month else "false"
        self.run(f"""
            CREATE TABLE work_order AS
            WITH b AS (
                SELECT i, TIMESTAMP '{PERIOD_START}' + to_seconds(pk('wo', 't', i, {EVENT_SECONDS}))
                           AS reported_at,
                       pk('wo', 'eq', i, {self.p.equipment}) AS e,
                       u('wo', 'ty', i) AS uty, u('wo', 'st', i) AS ust, u('wo', 'jr', i) AS ujr,
                       pk('wo', 'sn', i, {len(senior)}) AS sn,
                       pk('wo', 'jn', i, {len(junior)}) AS jn,
                       u('wo', 'dt', i) AS udt, u('wo', 'rp', i) AS urp, u('wo', 'ff', i) AS uff,
                       pk('wo', 'ft', i, {len(faults)}) AS ft
                FROM range({self.p.work_orders}) t(i)
            ), c AS (
                SELECT *,
                       CASE WHEN uty < {cut1} THEN {lit(types[0]["name"])}
                            WHEN uty < {cut2} THEN {lit(types[1]["name"])}
                            ELSE {lit(types[2]["name"])} END AS order_type,
                       CASE WHEN ust < 0.93 THEN '已完成' WHEN ust < 0.97 THEN '处理中'
                            WHEN ust < 0.99 THEN '待处理' ELSE '已取消' END AS status,
                       ujr < CASE WHEN {jcond} THEN 0.75 ELSE {share} END AS junior
                FROM b
            ), d AS (
                SELECT *,
                       CASE order_type WHEN '故障维修' THEN 20 + floor(360 * udt * udt)
                                       WHEN '计划维修' THEN 60 + floor(120 * udt)
                                       ELSE floor(30 * udt) END::INTEGER AS downtime_minutes
                FROM c
            ), n AS (
                SELECT *, row_number() OVER (ORDER BY reported_at, i) AS rn FROM d
            )
            SELECT rn - 1 AS _idx,
                   'WO' || lpad(rn::VARCHAR, 7, '0') AS order_id,
                   eq.equipment_code,
                   reported_at,
                   CASE WHEN status = '已完成' THEN reported_at + to_minutes(
                       (15 + floor(downtime_minutes * (0.5 + 0.4 * urp)))::BIGINT) END
                       AS finished_at,
                   order_type,
                   status,
                   CASE WHEN order_type = '故障维修' THEN {lit(faults)}[ft + 1] END AS fault_type,
                   CASE WHEN junior THEN {lit(junior)}[jn + 1] ELSE {lit(senior)}[sn + 1] END
                       AS technician,
                   downtime_minutes,
                   CASE WHEN status = '已完成' THEN
                       (15 + floor(downtime_minutes * (0.5 + 0.4 * urp)))::INTEGER END
                       AS repair_minutes,
                   CASE WHEN order_type = '故障维修' AND status = '已完成' THEN
                       uff < CASE WHEN junior THEN {rate["junior"]} ELSE {rate["senior"]} END
                       END AS is_first_fix
            FROM n JOIN equipment AS eq ON eq._idx = n.e
            ORDER BY rn
        """)

    # ------------------------------------------------------------ 备件领用

    def spare_parts(self) -> None:
        cats = self.parts["part_categories"]
        expanded = [k for k, c in enumerate(cats) for _ in range(int(c["weight"]))]
        names = [c["name"] for c in cats]
        codes = [c["code"] for c in cats]
        prices = [float(c["base_price"]) for c in cats]
        per = int(self.parts["parts_per_category"])
        self.run(f"""
            CREATE TABLE spare_part_usage AS
            WITH b AS (
                SELECT i, pk('sp', 'wo', i, {self.p.work_orders}) AS w,
                       {lit(expanded)}[pk('sp', 'cat', i, {len(expanded)}) + 1] AS k,
                       pk('sp', 'pn', i, {per}) AS pn, 1 + pk('sp', 'q', i, 4) AS qty,
                       u('sp', 'pr', i) AS upr, pk('sp', 'm', i, 240) AS dm
                FROM range({self.p.spare_parts}) t(i)
            ), c AS (
                SELECT b.*, wo.order_id, wo.equipment_code,
                       wo.reported_at + to_minutes(dm) AS _used_local,
                       round({lit(prices)}[k + 1] * (0.8 + 0.4 * upr), 2)::DECIMAL(12, 2)
                           AS unit_price
                FROM b JOIN work_order AS wo ON wo._idx = b.w
            )
            SELECT i AS _idx,
                   'SU' || lpad((i + 1)::VARCHAR, 8, '0') AS usage_id,
                   order_id AS work_order_id,
                   equipment_code,
                   (_used_local - INTERVAL {UTC_OFFSET_HOURS} HOUR)::TIMESTAMPTZ AS used_at,
                   {lit(names)}[k + 1] AS part_category,
                   {lit(codes)}[k + 1] || '-' || lpad((pn + 1)::VARCHAR, 3, '0') AS part_no,
                   qty::INTEGER AS qty,
                   unit_price,
                   (qty * unit_price)::DECIMAL(14, 2) AS amount,
                   _used_local
            FROM c ORDER BY i
        """)

    # ------------------------------------------------------------ 设备日运行

    def daily(self) -> None:
        if not self.p.daily_days or self.p.daily_start is None:
            return
        self.run(f"""
            CREATE TABLE equipment_daily AS
            WITH days AS (
                SELECT DATE '{self.p.daily_start}' + d::INTEGER AS run_date, d
                FROM range({self.p.daily_days}) t(d)
            ), wo AS (
                SELECT equipment_code, CAST(reported_at AS DATE) AS run_date,
                       sum(downtime_minutes) AS dm
                FROM work_order GROUP BY ALL
            )
            SELECT e.equipment_code, days.run_date,
                   e._planned_hours::DECIMAL(6, 2) AS planned_hours,
                   CASE WHEN days.run_date >= DATE '{TODAY}' THEN NULL
                        ELSE round(greatest(e._planned_hours - coalesce(wo.dm, 0) / 60.0
                             - 0.5 * u('ed', 'n', e._idx * 100000 + days.d), 0), 2)
                        END::DECIMAL(6, 2) AS run_hours,
                   e._idx * 100000 + days.d AS _idx
            FROM equipment AS e CROSS JOIN days
            LEFT JOIN wo ON wo.equipment_code = e.equipment_code AND wo.run_date = days.run_date
            ORDER BY days.run_date, e.equipment_code
        """)

    # ------------------------------------------------------------ 保养计划

    def plans(self) -> None:
        if not self.p.plans:
            return
        types = self.plant["plan_types"]
        self.run(f"""
            CREATE TABLE maintenance_plan AS
            WITH b AS (
                SELECT i, pk('mp', 'eq', i, {self.p.equipment}) AS e,
                       DATE '{PERIOD_START}' + pk('mp', 'd', i, 730)::INTEGER AS planned_date,
                       pk('mp', 'ty', i, {len(types)}) AS ty, u('mp', 'st', i) AS ust,
                       pk('mp', 'early', i, 3) AS early, pk('mp', 'late', i, 10) AS late
                FROM range({self.p.plans}) t(i)
            ), c AS (
                SELECT *,
                       CASE WHEN planned_date >= DATE '{TODAY}' THEN '未开始'
                            WHEN ust < 0.03 THEN '已取消'
                            WHEN ust < 0.95 THEN '已完成' ELSE '未完成' END AS status,
                       row_number() OVER (ORDER BY planned_date, i) AS rn
                FROM b
            )
            SELECT rn - 1 AS _idx,
                   'MP' || lpad(rn::VARCHAR, 6, '0') AS plan_id,
                   eq.equipment_code,
                   {lit(types)}[ty + 1] AS plan_type,
                   planned_date,
                   CASE WHEN status = '已完成' THEN
                       CASE WHEN ust < 0.80 THEN planned_date - early::INTEGER
                            ELSE planned_date + (1 + late)::INTEGER END END AS completed_on,
                   status
            FROM c JOIN equipment AS eq ON eq._idx = c.e
            ORDER BY rn
        """)

    # ------------------------------------------------------------ 设备读数

    def readings(self) -> None:
        n_eq = self.p.equipment
        if self.p.readings:
            total = self.p.readings
            ticks = -(-total // (2 * n_eq))
        else:  # eval:每台设备每天两条读数,截至今天之前
            ticks = EVENT_SECONDS // 86400
            total = ticks * 2 * n_eq
        step = EVENT_SECONDS // ticks
        metrics = self.plant["metrics"]
        start_utc = f"TIMESTAMP '{PERIOD_START}' - INTERVAL {UTC_OFFSET_HOURS} HOUR"
        self.run(f"""
            CREATE TABLE scada_readings AS
            WITH b AS (
                SELECT i, i % 2 AS m, (i // 2) % {n_eq} AS e, i // {2 * n_eq} AS k
                FROM range({total}) t(i)
            )
            SELECT ('EQ-' || lpad((e + 1)::VARCHAR, 4, '0')) AS device_code,
                   ({start_utc} + to_seconds(k * {step} + pk('rd', 'o', i, {max(step, 1)})))
                       ::TIMESTAMPTZ AS read_at,
                   {lit(metrics)}[m + 1] AS metric,
                   CASE WHEN m = 0 THEN round(45 + 15 * u('rd', 'v', i), 2)
                        ELSE round(1.5 + 3 * u('rd', 'v', i), 3) END AS value,
                   i AS _idx
            FROM b ORDER BY i
        """)
