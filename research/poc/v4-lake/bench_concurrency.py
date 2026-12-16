"""V4-5 并发:多个独立进程(各自一个 DuckDB 实例,挂同一租户目录)同时读写同一张表。

场景(进程对齐到同一起跑时刻):
  S1 一写一读 60 秒:写进程每秒插入一批(1000 行,同批同 batch_id);读进程反复统计,
     校验「看到的每一批都是完整的」「总行数 = 批数 × 1000」「批数不回退」,并做一次事务内重复读。
  S2 两个写进程同时往同一张表插入(各每秒 5 批,30 秒):看是否报冲突、是否丢批。
  S3 两个进程同时 UPDATE 同一张表(随机命中 20 批里的一批,20 秒):看逻辑冲突与是否丢更新。
  S4 一个写进程每秒插入 + 一个进程每 5 秒合并小文件(30 秒):同步与压缩并行是否互相打断。
结束后按成功提交数核对表内数据。
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
import time

import duckdb

from common import HERE, RESULTS, attach_lake, lockdown, new_duck, reset_meta

BATCH = 1000


def _err(e: Exception) -> str:
    # 冲突原因在报错的后续行里,保留全部行
    return f"{type(e).__name__}: {' | '.join(str(e).replace(str(HERE), '.').splitlines())[:400]}"


def _session():
    con = new_duck()
    attach_lake(con, "t1")
    lockdown(con, "t1")
    return con


def _pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    return round(s[max(0, -(-len(s) * p // 100) - 1)], 4)


def _wait(start: float) -> None:
    time.sleep(max(0.0, start - time.time()))


def role_writer(table: str, start: float, seconds: float, interval: float, wid: int) -> dict:
    con = _session()
    _wait(start)
    ok, lat, errors, k = 0, [], {}, 0
    end = start + seconds
    while time.time() < end:
        tick = time.time()
        bid = wid * 1_000_000 + k
        k += 1
        t = time.perf_counter()
        try:
            con.execute(f"INSERT INTO lake.{table} SELECT {bid}, range, 0.0, 'w{wid}' FROM range({BATCH})")
            ok += 1
            lat.append(time.perf_counter() - t)
        except duckdb.Error as e:
            errors[_err(e)] = errors.get(_err(e), 0) + 1
        time.sleep(max(0.0, interval - (time.time() - tick)))
    con.close()
    return {"role": f"writer{wid}", "attempts": k, "ok": ok, "failed": k - ok, "errors": errors,
            "commit_p50_s": _pct(lat, 50), "commit_p95_s": _pct(lat, 95), "commit_max_s": _pct(lat, 100)}


def role_reader(table: str, start: float, seconds: float) -> dict:
    con = _session()
    _wait(start)
    reads, bad, regress, errors, lat, last = 0, [], 0, {}, [], -1
    sql = f"""SELECT coalesce(sum(c), 0), count(*), coalesce(min(c), 0), coalesce(max(c), 0)
              FROM (SELECT batch_id, count(*) AS c FROM lake.{table} GROUP BY 1)"""
    # 先做一次事务内重复读:等写进程先提交几批,再开事务;两次读之间写进程会继续提交,
    # 快照隔离下事务内两次结果应相同,提交后才看到新批
    time.sleep(1.5)
    con.execute("BEGIN")
    first = con.execute(f"SELECT count(*) FROM lake.{table}").fetchone()[0]
    time.sleep(2.5)
    second = con.execute(f"SELECT count(*) FROM lake.{table}").fetchone()[0]
    con.execute("COMMIT")
    outside = con.execute(f"SELECT count(*) FROM lake.{table}").fetchone()[0]
    end = start + seconds
    while time.time() < end:
        t = time.perf_counter()
        try:
            rows, batches, cmin, cmax = con.execute(sql).fetchone()
        except duckdb.Error as e:
            errors[_err(e)] = errors.get(_err(e), 0) + 1
            continue
        lat.append(time.perf_counter() - t)
        reads += 1
        complete = rows == batches * BATCH and (batches == 0 or cmin == cmax == BATCH)
        if not complete:
            bad.append([rows, batches, cmin, cmax])
        if batches < last:
            regress += 1
        last = batches
    con.close()
    return {"role": "reader", "reads": reads, "inconsistent_reads": len(bad), "inconsistent_samples": bad[:5],
            "batch_count_went_backwards": regress, "errors": errors,
            "read_p50_s": _pct(lat, 50), "read_p95_s": _pct(lat, 95), "last_batches_seen": last,
            "repeatable_read_in_txn": {"first": first, "second": second, "after_commit": outside}}


def role_updater(table: str, start: float, seconds: float, uid: int) -> dict:
    con = _session()
    _wait(start)
    rnd = random.Random(uid)
    ok, attempts, errors = 0, 0, {}
    end = start + seconds
    while time.time() < end:
        attempts += 1
        try:
            con.execute(f"UPDATE lake.{table} SET v = v + 1 WHERE batch_id = {rnd.randrange(20)}")
            ok += 1
        except duckdb.Error as e:
            errors[_err(e)] = errors.get(_err(e), 0) + 1
        time.sleep(0.05)
    con.close()
    return {"role": f"updater{uid}", "attempts": attempts, "ok": ok, "failed": attempts - ok, "errors": errors}


def role_compactor(table: str, start: float, seconds: float) -> dict:
    con = _session()
    _wait(start)
    ok, attempts, errors, merged = 0, 0, {}, 0
    end = start + seconds
    while time.time() < end:
        time.sleep(5)
        attempts += 1
        try:
            merged += len(con.execute("CALL ducklake_merge_adjacent_files('lake')").fetchall())
            ok += 1
        except duckdb.Error as e:
            errors[_err(e)] = errors.get(_err(e), 0) + 1
    con.close()
    return {"role": "compactor", "attempts": attempts, "ok": ok, "failed": attempts - ok, "errors": errors,
            "merge_result_rows": merged}


ROLES = {"writer": role_writer, "reader": role_reader, "updater": role_updater, "compactor": role_compactor}


def launch(specs: list[list[str]]) -> list[dict]:
    """同时起多个角色子进程,等全部结束,收集各自 JSON。"""
    procs = [subprocess.Popen([sys.executable, __file__, "--role", *s], cwd=HERE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for s in specs]
    out = []
    for p in procs:
        stdout, stderr = p.communicate(timeout=300)
        if p.returncode != 0:
            raise RuntimeError(f"角色进程失败:{stderr}")
        out.append(json.loads(stdout.strip().splitlines()[-1]))
    return out


def scenario(table: str, specs_fn, prefill_batches: int = 0) -> dict:
    con = _session()
    con.execute(f"CREATE TABLE lake.{table} (batch_id BIGINT, seq BIGINT, v DOUBLE, writer VARCHAR)")
    if prefill_batches:
        con.execute(f"INSERT INTO lake.{table} SELECT b, s, 0.0, 'prefill' "
                    f"FROM range({prefill_batches}) r(b), range({BATCH}) q(s)")
    con.close()
    start = time.time() + 4  # 留出各进程建实例、挂目录的时间
    roles = launch(specs_fn(str(start)))
    con = _session()
    rows, sum_v = con.execute(f"SELECT count(*), coalesce(sum(v), 0) FROM lake.{table}").fetchone()
    files = con.execute(f"SELECT count(*) FROM ducklake_list_files('lake', '{table}')").fetchone()[0]
    con.close()
    return {"roles": roles, "final_rows": rows, "final_sum_v": sum_v, "final_live_data_files": files}


def main() -> dict:
    reset_meta()
    res = {}
    s1 = scenario("s1_events", lambda st: [["writer", "s1_events", st, "60", "1.0", "1"],
                                           ["reader", "s1_events", st, "60"]])
    w = s1["roles"][0]
    s1["check_rows_match_ok_batches"] = s1["final_rows"] == w["ok"] * BATCH
    res["S1_一写一读_60秒"] = s1

    s2 = scenario("s2_events", lambda st: [["writer", "s2_events", st, "30", "0.2", "1"],
                                           ["writer", "s2_events", st, "30", "0.2", "2"]])
    s2["check_rows_match_ok_batches"] = s2["final_rows"] == sum(r["ok"] for r in s2["roles"]) * BATCH
    res["S2_两进程同时插入同表_30秒"] = s2

    s3 = scenario("s3_events", lambda st: [["updater", "s3_events", st, "20", "1"],
                                           ["updater", "s3_events", st, "20", "2"]], prefill_batches=20)
    s3["check_no_lost_update"] = s3["final_sum_v"] == sum(r["ok"] for r in s3["roles"]) * BATCH
    res["S3_两进程同时更新同表_20秒"] = s3

    s4 = scenario("s4_events", lambda st: [["writer", "s4_events", st, "30", "1.0", "1"],
                                           ["compactor", "s4_events", st, "30"]])
    s4["check_rows_match_ok_batches"] = s4["final_rows"] == s4["roles"][0]["ok"] * BATCH
    res["S4_插入与合并小文件并行_30秒"] = s4

    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "concurrency.json").write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    return res


def _role_main(argv: list[str]) -> dict:
    name, table, start, seconds, *rest = argv
    fn = ROLES[name]
    if name == "writer":
        return fn(table, float(start), float(seconds), float(rest[0]), int(rest[1]))
    if name == "updater":
        return fn(table, float(start), float(seconds), int(rest[0]))
    return fn(table, float(start), float(seconds))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--role":
        print(json.dumps(_role_main(sys.argv[2:]), ensure_ascii=False))
    else:
        print(json.dumps(main(), ensure_ascii=False, indent=1))
