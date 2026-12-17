"""eval 档注入的 20 个已知异常与 15 个预置数据问题(《10》§5.1;17 §6.1)。

异常给洞察评测用(是否异常、首位贡献维度与成员),问题给质量规则评测用(每个问题应被抓到)。
两者都「固定写在生成脚本里」:下面的表就是唯一来源,生成时另写 `anomalies.json`、`problems.json`
供评测器读金标准。行的挑选用种子派生的哈希,且同一张表上不同问题取不相交的行(按行号取模分带)。
"""

# SQL 全由冻结词典与档参数拼成(不接外部输入),参数化不了表名与列名,故整文件放开 S608。
# ruff: noqa: S608

from __future__ import annotations

from typing import Any

import duckdb

from tests.fixtures.maintenance.core import lit

# 一号到四号是《10》§5.1 点名的四个;其余 16 个大小、方向、维度各不相同。
# rules:(度量, 月份, 维度, 成员, 系数)。度量:downtime 停机分钟、repair 修复分钟、amount 备件金额、
# qty 备件数量(金额同比)、run 实际运行小时、hours 计划与实际运行小时、plan_miss 计划未完成比例、
# daily_missing 删日表行、first_fix 学徒占比(生成时处理,见 core.work_orders)。
ANOMALIES: list[dict[str, Any]] = [
    {
        "id": "A01",
        "metric": "停机时长",
        "month": "2026-08",
        "dimension": "line",
        "member": "二号线",
        "direction": "up",
        "rules": [("downtime", "2026-08", "line", "二号线", 3.0)],
        "description": "二号线停机时长约为平时 3 倍",
    },
    {
        "id": "A02",
        "metric": "备件消耗金额",
        "month": "2026-10",
        "dimension": "part_category",
        "member": "轴承",
        "direction": "up",
        "rules": [
            ("amount", "2026-10", "part_category", "轴承", 16.0),
            ("amount", "2026-10", "part_category", "!轴承", 1.06),
        ],
        "description": "备件金额尖峰,增量约 85% 来自轴承类(轴承约 16 倍,其余类别约 1.06 倍)",
    },
    {
        "id": "A03",
        "metric": "一次修复率",
        "month": "2026-06",
        "dimension": "technician",
        "member": "学徒",
        "direction": "down",
        "rules": [("first_fix", "2026-06", "", "", 0.75)],
        "description": "一次修复率下降,由维修人结构变化(学徒接单占比 15% → 75%)引起",
    },
    {
        "id": "A04",
        "metric": "实际运行小时",
        "month": "2026-09",
        "dimension": "equipment_code",
        "member": "EQ-0017",
        "direction": "missing",
        "rules": [("daily_missing", "2026-09-10:2026-09-12", "equipment_code", "EQ-0017", 0.0)],
        "description": "EQ-0017 日运行数据缺 3 天(2026-09-10 至 12)",
    },
    {
        "id": "A05",
        "metric": "停机时长",
        "month": "2025-03",
        "dimension": "line",
        "member": "一号线",
        "direction": "down",
        "rules": [("downtime", "2025-03", "line", "一号线", 0.4)],
        "description": "一号线停机时长降到平时四成",
    },
    {
        "id": "A06",
        "metric": "停机时长",
        "month": "2025-07",
        "dimension": "category",
        "member": "空压机",
        "direction": "up",
        "rules": [("downtime", "2025-07", "category", "空压机", 2.5)],
        "description": "空压机停机时长升到 2.5 倍",
    },
    {
        "id": "A07",
        "metric": "实际运行小时",
        "month": "2025-11",
        "dimension": "line",
        "member": "三号线",
        "direction": "down",
        "rules": [("run", "2025-11", "line", "三号线", 0.7)],
        "description": "三号线实际运行小时降到七成",
    },
    {
        "id": "A08",
        "metric": "备件消耗金额",
        "month": "2026-02",
        "dimension": "category",
        "member": "冲压机",
        "direction": "up",
        "rules": [("amount", "2026-02", "category", "冲压机", 3.0)],
        "description": "冲压机备件金额升到 3 倍",
    },
    {
        "id": "A09",
        "metric": "停机时长",
        "month": "2026-04",
        "dimension": "workshop",
        "member": "车间C",
        "direction": "up",
        "rules": [("downtime", "2026-04", "workshop", "车间C", 1.8)],
        "description": "车间C 停机时长升到 1.8 倍",
    },
    {
        "id": "A10",
        "metric": "备件数量",
        "month": "2025-05",
        "dimension": "part_category",
        "member": "密封件",
        "direction": "up",
        "rules": [("qty", "2025-05", "part_category", "密封件", 4.0)],
        "description": "密封件领用数量(与金额)升到 4 倍",
    },
    {
        "id": "A11",
        "metric": "MTTR",
        "month": "2026-01",
        "dimension": "category",
        "member": "注塑机",
        "direction": "up",
        "rules": [("repair", "2026-01", "category", "注塑机", 2.2)],
        "description": "注塑机修复时间升到 2.2 倍",
    },
    {
        "id": "A12",
        "metric": "计划完成率",
        "month": "2026-03",
        "dimension": "line",
        "member": "一号线",
        "direction": "down",
        "rules": [("plan_miss", "2026-03", "line", "一号线", 0.4)],
        "description": "一号线保养计划完成率下降(四成计划未完成)",
    },
    {
        "id": "A13",
        "metric": "停机时长",
        "month": "2025-12",
        "dimension": "category",
        "member": "机器人",
        "direction": "down",
        "rules": [("downtime", "2025-12", "category", "机器人", 0.3)],
        "description": "机器人停机时长降到三成",
    },
    {
        "id": "A14",
        "metric": "备件消耗金额",
        "month": "2026-05",
        "dimension": "part_category",
        "member": "电机",
        "direction": "up",
        "rules": [("amount", "2026-05", "part_category", "电机", 2.0)],
        "description": "电机类备件金额翻倍",
    },
    {
        "id": "A15",
        "metric": "计划运行小时",
        "month": "2026-07",
        "dimension": "workshop",
        "member": "车间A",
        "direction": "up",
        "rules": [("hours", "2026-07", "workshop", "车间A", 1.3)],
        "description": "车间A 加班:计划与实际运行小时都升到 1.3 倍",
    },
    {
        "id": "A16",
        "metric": "MTTR",
        "month": "2025-04",
        "dimension": "category",
        "member": "数控机床",
        "direction": "down",
        "rules": [("repair", "2025-04", "category", "数控机床", 0.5)],
        "description": "数控机床修复时间减半",
    },
    {
        "id": "A17",
        "metric": "停机时长",
        "month": "2026-09",
        "dimension": "line",
        "member": "三号线",
        "direction": "up",
        "rules": [("downtime", "2026-09", "line", "三号线", 1.6)],
        "description": "三号线停机时长升到 1.6 倍",
    },
    {
        "id": "A18",
        "metric": "备件消耗金额",
        "month": "2025-08",
        "dimension": "part_category",
        "member": "滤芯",
        "direction": "down",
        "rules": [("amount", "2025-08", "part_category", "滤芯", 0.2)],
        "description": "滤芯金额降到两成",
    },
    {
        "id": "A19",
        "metric": "实际运行小时",
        "month": "2026-11",
        "dimension": "line",
        "member": "二号线",
        "direction": "down",
        "rules": [("run", "2026-11", "line", "二号线", 0.8)],
        "description": "二号线实际运行小时降到八成",
    },
    {
        "id": "A20",
        "metric": "停机时长",
        "month": "2025-10",
        "dimension": "workshop",
        "member": "车间D",
        "direction": "up",
        "rules": [("downtime", "2025-10", "workshop", "车间D", 2.0)],
        "description": "车间D 停机时长翻倍",
    },
]

FIRST_FIX_MONTH = "2026-06"


def _equip_filter(dim: str, member: str) -> str:
    return f"equipment_code IN (SELECT equipment_code FROM equipment WHERE {dim} = {lit(member)})"


def _member_filter(dim: str, member: str) -> str:
    if dim == "part_category":
        if member.startswith("!"):
            return f"part_category <> {lit(member[1:])}"
        return f"part_category = {lit(member)}"
    return _equip_filter(dim, member)


def apply_work_order_anomalies(con: duckdb.DuckDBPyConnection) -> None:
    for rule in _rules({"downtime", "repair"}):
        metric, month, dim, member, factor = rule
        where = f"strftime(reported_at, '%Y-%m') = {lit(month)} AND {_member_filter(dim, member)}"
        if metric == "downtime":
            con.execute(
                f"UPDATE work_order SET downtime_minutes = "
                f"round(downtime_minutes * {factor})::INTEGER WHERE {where}"
            )
        else:
            con.execute(
                f"UPDATE work_order SET repair_minutes = "
                f"round(repair_minutes * {factor})::INTEGER WHERE {where}"
            )
    con.execute(
        "UPDATE work_order SET finished_at = reported_at + to_minutes(repair_minutes::BIGINT)"
        " WHERE repair_minutes IS NOT NULL"
    )


def apply_spare_part_anomalies(con: duckdb.DuckDBPyConnection) -> None:
    for metric, month, dim, member, factor in _rules({"amount", "qty"}):
        where = f"strftime(_used_local, '%Y-%m') = {lit(month)} AND {_member_filter(dim, member)}"
        if metric == "qty":
            con.execute(
                f"UPDATE spare_part_usage SET qty = round(qty * {factor})::INTEGER WHERE {where}"
            )
            con.execute(
                "UPDATE spare_part_usage SET amount = (qty * unit_price)::DECIMAL(14, 2) "
                f"WHERE {where}"
            )
        else:
            con.execute(
                f"UPDATE spare_part_usage SET amount = "
                f"round(amount * {factor}, 2)::DECIMAL(14, 2) WHERE {where}"
            )


def apply_daily_anomalies(con: duckdb.DuckDBPyConnection) -> None:
    for metric, month, dim, member, factor in _rules({"run", "hours", "daily_missing"}):
        if metric == "daily_missing":
            first, last = month.split(":")
            con.execute(
                f"DELETE FROM equipment_daily WHERE {dim} = {lit(member)} AND run_date "
                f"BETWEEN DATE {lit(first)} AND DATE {lit(last)}"
            )
            continue
        where = f"strftime(run_date, '%Y-%m') = {lit(month)} AND {_equip_filter(dim, member)}"
        cols = ["run_hours"] if metric == "run" else ["run_hours", "planned_hours"]
        sets = ", ".join(f"{c} = round({c} * {factor}, 2)::DECIMAL(6, 2)" for c in cols)
        con.execute(f"UPDATE equipment_daily SET {sets} WHERE {where}")


def apply_plan_anomalies(con: duckdb.DuckDBPyConnection) -> None:
    for _, month, dim, member, factor in _rules({"plan_miss"}):
        con.execute(f"""
            UPDATE maintenance_plan SET status = '未完成', completed_on = NULL
            WHERE strftime(planned_date, '%Y-%m') = {lit(month)} AND {_equip_filter(dim, member)}
              AND status = '已完成' AND u('mp', 'a12', _idx) < {factor}
        """)


def _rules(kinds: set[str]) -> list[tuple[str, str, str, str, float]]:
    return [r for a in ANOMALIES for r in a["rules"] if r[0] in kinds]


def anomalies_doc() -> list[dict[str, Any]]:
    return [{k: v for k, v in a.items() if k != "rules"} for a in ANOMALIES]


# ---------------------------------------------------------------- 预置数据问题

# (编号, 表, 行数, 说明, 取行条件, 改法);改法是作用在选中行上的 SQL 片段,`{rows}` 是选中行的条件。
PROBLEMS: list[tuple[str, str, int, str, str, str]] = [
    (
        "P01",
        "work_order",
        2,
        "重复工单号",
        "true",
        "INSERT INTO work_order SELECT * REPLACE (_idx + 10000000 AS _idx) FROM work_order "
        "WHERE {rows}",
    ),
    (
        "P02",
        "work_order",
        5,
        "空设备编码",
        "true",
        "UPDATE work_order SET equipment_code = NULL WHERE {rows}",
    ),
    (
        "P03",
        "spare_part_usage",
        3,
        "负金额",
        "true",
        "UPDATE spare_part_usage SET amount = -amount WHERE {rows}",
    ),
    (
        "P04",
        "work_order",
        4,
        "完工早于报修",
        "status = '已完成'",
        "UPDATE work_order SET finished_at = reported_at - INTERVAL 2 HOUR, repair_minutes = -120 "
        "WHERE {rows}",
    ),
    (
        "P05",
        "work_order",
        3,
        "孤儿设备编码(台账里没有)",
        "true",
        "UPDATE work_order SET equipment_code = 'EQ-9999' WHERE {rows}",
    ),
    (
        "P06",
        "scada_readings",
        0,
        "读数分区 3 天未更新(最新只到 2026-12-12)",
        "true",
        "DELETE FROM scada_readings WHERE read_at >= TIMESTAMPTZ '2026-12-12 16:00:00+00'",
    ),
    (
        "P07",
        "spare_part_usage",
        3,
        "设备编码不规范(小写、尾随空格)",
        "true",
        "UPDATE spare_part_usage SET equipment_code = lower(equipment_code) || ' ' WHERE {rows}",
    ),
    (
        "P08",
        "spare_part_usage",
        2,
        "数量为 0 而金额大于 0",
        "true",
        "UPDATE spare_part_usage SET qty = 0 WHERE {rows}",
    ),
    (
        "P09",
        "spare_part_usage",
        2,
        "整行重复的领用记录",
        "true",
        "INSERT INTO spare_part_usage SELECT * REPLACE (_idx + 10000000 AS _idx) "
        "FROM spare_part_usage WHERE {rows}",
    ),
    (
        "P10",
        "maintenance_plan",
        3,
        "状态已完成但没有完成日期",
        "status = '已完成'",
        "UPDATE maintenance_plan SET completed_on = NULL WHERE {rows}",
    ),
    (
        "P11",
        "equipment_daily",
        3,
        "实际运行小时大于计划运行小时",
        "run_hours IS NOT NULL",
        "UPDATE equipment_daily SET run_hours = planned_hours + 5 WHERE {rows}",
    ),
    (
        "P12",
        "work_order",
        2,
        "停机分钟为负",
        "true",
        "UPDATE work_order SET downtime_minutes = -downtime_minutes - 1 WHERE {rows}",
    ),
    (
        "P13",
        "work_order",
        2,
        "报修时间在未来",
        "true",
        "UPDATE work_order SET reported_at = TIMESTAMP '2027-03-01 09:00:00', finished_at = NULL, "
        "repair_minutes = NULL, status = '待处理', is_first_fix = NULL WHERE {rows}",
    ),
    (
        "P14",
        "erp_equipment",
        2,
        "采购日期为占位值 1900-01-01",
        "true",
        "UPDATE erp_equipment SET purchase_date = DATE '1900-01-01' WHERE {rows}",
    ),
    (
        "P15",
        "work_order",
        4,
        "已完成工单缺维修人",
        "status = '已完成'",
        "UPDATE work_order SET technician = NULL WHERE {rows}",
    ),
]

KEYS = {
    "work_order": "order_id",
    "spare_part_usage": "usage_id",
    "maintenance_plan": "plan_id",
    "equipment_daily": "equipment_code || '@' || run_date::VARCHAR",
    "erp_equipment": "equipment_code",
    "scada_readings": "device_code",
}
PUBLIC_NAMES = {
    "work_order": "dwd.work_order",
    "spare_part_usage": "dwd.spare_part_usage",
    "maintenance_plan": "dwd.maintenance_plan",
    "equipment_daily": "dws.equipment_daily",
    "erp_equipment": "raw.erp_equipment",
    "scada_readings": "raw.scada_readings",
}


def apply_problems(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for band, (pid, table, count, desc, cond, change) in enumerate(PROBLEMS, start=1):
        keys: list[str] = []
        if count:
            idx_col = "_idx" if table != "erp_equipment" else "hash(equipment_code)"
            rows = con.execute(f"""
                SELECT {idx_col} AS k, {KEYS[table]} AS key FROM {table}
                WHERE ({idx_col}) % 31 = {band} AND {cond}
                ORDER BY hash({lit(pid)}, {idx_col}) LIMIT {count}
            """).fetchall()
            picked = ", ".join(str(r[0]) for r in rows)
            keys = sorted(str(r[1]) for r in rows)
            where = f"({idx_col}) IN ({picked})"
        else:
            where = "true"
        con.execute(change.format(rows=where))
        out.append({"id": pid, "table": PUBLIC_NAMES[table], "description": desc, "keys": keys})
    return out
