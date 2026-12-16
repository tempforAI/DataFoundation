"""V4-3/4/6 写入、按主键合并、快照与时间回溯、维护函数、元数据库开销。

租户 t1,会话按方案默认 2 线程 / 512MB。步骤:
  建表 → 一次插入 100 万行 → MERGE INTO 10 万行变更(5 万更新 + 5 万新增)
  → 快照列表与时间回溯 → 50 个小批次(每批 1000 行,模拟每分钟增量)
  → 维护:合并小文件 → 重写含删除的文件 → 过期快照 → 清理旧文件
每一步记录耗时、当前快照引用的文件(元数据口径)、目录里的文件(磁盘口径)、元数据 schema 占用。
另对 t2 单独验证一次 CHECKPOINT(一条语句跑全套维护)。
"""

from __future__ import annotations

import json
import time

import duckdb

from common import (
    RESULTS,
    attach_lake,
    disk_files,
    live_files,
    lockdown,
    metadata_footprint,
    new_duck,
    pg_admin,
    reset_meta,
    role,
)

N_ROWS = 1_000_000
N_UPDATE = 50_000
N_INSERT = 50_000
SMALL_BATCHES = 50
SMALL_BATCH_ROWS = 1000

GEN = """
    SELECT i AS id, (1 + hash(i * 3) % 1000)::INT AS device_id,
           TIMESTAMP '2026-01-01' + to_seconds(i * 30) AS ts,
           (hash(i * 7) % 100000) / 100.0 AS value,
           CASE WHEN hash(i * 13) % 100 < 90 THEN 'ok' ELSE 'warn' END AS status
    FROM range({lo}, {hi}) r(i)"""


def snapshot_id(con) -> int:
    return con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()[0]


def state(con, label: str, elapsed: float | None, tenant: str = "t1", table: str = "readings") -> dict:
    s = {"step": label, "elapsed_s": None if elapsed is None else round(elapsed, 3),
         "rows": con.execute(f"SELECT count(*) FROM lake.{table}").fetchone()[0],
         "snapshots": con.execute("SELECT count(*) FROM ducklake_snapshots('lake')").fetchone()[0],
         "live": live_files(con, table), "disk": disk_files(tenant), "metadata": metadata_footprint(tenant)}
    print(json.dumps(s, ensure_ascii=False))
    return s


def timed(con, sql: str) -> tuple[float, list]:
    t = time.perf_counter()
    rows = con.execute(sql).fetchall()
    return time.perf_counter() - t, rows


def pg_connections(tenant: str) -> int:
    with pg_admin() as c:
        return c.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (role(tenant),)).fetchone()[0]


def run_t1() -> dict:
    con = new_duck()
    out: dict = {"steps": []}
    with pg_admin() as c:
        c.execute("SELECT 1")
    first_attach = attach_lake(con, "t1")
    lockdown(con, "t1")
    out["first_attach_s"] = round(first_attach, 3)
    out["metadata_empty_catalog"] = metadata_footprint("t1")
    out["pg_connections_idle_attached"] = pg_connections("t1")

    con.execute("CREATE TABLE lake.readings (id BIGINT, device_id INT, ts TIMESTAMP, value DOUBLE, status VARCHAR)")
    el, _ = timed(con, "INSERT INTO lake.readings " + GEN.format(lo=0, hi=N_ROWS))
    out["steps"].append(state(con, "插入100万行", el))
    snap_after_insert = snapshot_id(con)
    sum_after_insert = con.execute("SELECT sum(value) FROM lake.readings").fetchone()[0]

    # 变更集:每隔 20 行改一行(5 万更新,打在所有数据文件上)+ 5 万新主键
    con.execute(f"""
        CREATE TEMP TABLE changes AS
        SELECT id, device_id, ts, value + 1000 AS value, 'fixed' AS status
        FROM ({GEN.format(lo=0, hi=N_ROWS)}) WHERE id % 20 = 0
        UNION ALL
        SELECT * FROM ({GEN.format(lo=N_ROWS, hi=N_ROWS + N_INSERT)})""")
    assert con.execute("SELECT count(*) FROM changes").fetchone()[0] == N_UPDATE + N_INSERT
    el, _ = timed(con, """
        MERGE INTO lake.readings t USING changes s ON t.id = s.id
        WHEN MATCHED THEN UPDATE SET value = s.value, status = s.status
        WHEN NOT MATCHED THEN INSERT VALUES (s.id, s.device_id, s.ts, s.value, s.status)""")
    out["steps"].append(state(con, "MERGE合并10万行变更", el))
    snap_after_merge = snapshot_id(con)
    out["merge_check"] = dict(zip(("rows", "fixed", "dup_ids"), con.execute("""
        SELECT count(*), count(*) FILTER (WHERE status = 'fixed'), count(*) - count(DISTINCT id)
        FROM lake.readings""").fetchone()))
    out["upsert_without_pk"] = _try(
        con, "INSERT INTO lake.readings SELECT * FROM changes LIMIT 1 ON CONFLICT DO NOTHING")

    # 时间回溯
    out["snapshots_list"] = [
        {"snapshot_id": r[0], "changes": str(r[1])[:200]}
        for r in con.execute("SELECT snapshot_id, changes FROM ducklake_snapshots('lake') ORDER BY 1").fetchall()]
    tt = con.execute(f"SELECT count(*), sum(value), count(*) FILTER (WHERE status = 'fixed') "
                     f"FROM lake.readings AT (VERSION => {snap_after_insert})").fetchone()
    out["time_travel"] = {"version": snap_after_insert, "rows": tt[0],
                          "sum_matches_pre_merge": abs(tt[1] - sum_after_insert) < 1e-6, "fixed_rows": tt[2]}
    el, _ = timed(con, f"SELECT count(*) FROM lake.readings AT (VERSION => {snap_after_insert})")
    out["time_travel"]["query_s"] = round(el, 4)

    # 小批次增量:每批一个事务,观察小文件
    t = time.perf_counter()
    base = N_ROWS + N_INSERT
    for b in range(SMALL_BATCHES):
        lo = base + b * SMALL_BATCH_ROWS
        con.execute("INSERT INTO lake.readings " + GEN.format(lo=lo, hi=lo + SMALL_BATCH_ROWS))
    out["steps"].append(state(con, f"{SMALL_BATCHES}个小批次各{SMALL_BATCH_ROWS}行", time.perf_counter() - t))
    expected_rows = base + SMALL_BATCHES * SMALL_BATCH_ROWS
    # 整数校验和:double 求和受合并顺序影响,不能用来判「数据没变」
    checksum_sql = ("SELECT count(*), sum(id), sum((value * 100)::BIGINT), "
                    "count(*) FILTER (WHERE status = 'fixed') FROM lake.readings")
    checksum = con.execute(checksum_sql).fetchone()

    # 维护
    el, r = timed(con, "CALL ducklake_merge_adjacent_files('lake')")
    out["steps"].append(state(con, "ducklake_merge_adjacent_files", el))
    el, r = timed(con, "CALL ducklake_rewrite_data_files('lake', 'readings', delete_threshold => 0.01)")
    out["rewrite_result"] = [list(x) for x in r]
    out["steps"].append(state(con, "ducklake_rewrite_data_files(阈值0.01)", el))
    el, r = timed(con, "CALL ducklake_expire_snapshots('lake', older_than => now())")
    out["expired_snapshots"] = len(r)
    out["steps"].append(state(con, "ducklake_expire_snapshots(早于当前)", el))
    out["time_travel_after_expire"] = _try(
        con, f"SELECT count(*) FROM lake.readings AT (VERSION => {snap_after_merge})")
    el, r = timed(con, "CALL ducklake_cleanup_old_files('lake', cleanup_all => true)")
    out["cleaned_files"] = len(r)
    out["steps"].append(state(con, "ducklake_cleanup_old_files(全部)", el))
    el, r = timed(con, "CALL ducklake_delete_orphaned_files('lake', dry_run => true, cleanup_all => true)")
    out["orphaned_files_dry_run"] = len(r)
    after = con.execute(checksum_sql).fetchone()
    out["data_unchanged_by_maintenance"] = after == checksum and after[0] == expected_rows
    out["pg_connections_after_work"] = pg_connections("t1")
    con.close()
    return out


def run_t2_checkpoint() -> dict:
    """一条 CHECKPOINT 跑全套维护:默认选项下过期与清理不会立刻删文件(delete_older_than 默认 2 天)。"""
    con = new_duck()
    attach_lake(con, "t2")
    lockdown(con, "t2")
    con.execute("CREATE TABLE lake.events (id BIGINT, v DOUBLE)")
    for b in range(30):
        con.execute(f"INSERT INTO lake.events SELECT range, random() FROM range({b * 1000}, {(b + 1) * 1000})")
    before = state(con, "30个小批次", None, "t2", "events")
    el, _ = timed(con, "CHECKPOINT lake")
    after = state(con, "CHECKPOINT(默认选项)", el, "t2", "events")
    # 每多一张表的元数据开销;每表只写 5 行,低于默认内联阈值(10 行),应不产生 Parquet 文件
    files_before = disk_files("t2")["files"]
    meta_before = metadata_footprint("t2")
    for i in range(9):
        con.execute(f"CREATE TABLE lake.extra_{i} (id INT, v VARCHAR)")
        con.execute(f"INSERT INTO lake.extra_{i} SELECT range, 'x' FROM range(5)")
    meta_after = metadata_footprint("t2")
    con.close()
    return {"before": before, "after": after,
            "per_extra_table": {"tables_added": 9, "metadata_before": meta_before, "metadata_after": meta_after,
                                "parquet_files_added_by_5_row_inserts": disk_files("t2")["files"] - files_before}}


def _try(con, sql: str) -> dict:
    try:
        return {"ok": True, "result": str(con.execute(sql).fetchall())[:200]}
    except duckdb.Error as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e).splitlines()[0][:250]}"}


def main() -> dict:
    reset_meta()
    result = {"t1": run_t1(), "t2_checkpoint": run_t2_checkpoint(),
              "metadata_final": {t: metadata_footprint(t) for t in ("t1", "t2")}}
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "write_maintenance.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return result


if __name__ == "__main__":
    r = main()
    brief = {k: v for k, v in r["t1"].items() if k not in ("steps", "snapshots_list")}
    print(json.dumps(brief, ensure_ascii=False, indent=1))
