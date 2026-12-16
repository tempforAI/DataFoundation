"""V4 关键结论固化。

- 读 results/*.json:把本次实测对应的结论写成断言(数字由 check_/bench_ 脚本产生)。
- live 用例:直接连测试容器现场复验(会重建 df_meta,需先按 README 起 Postgres 容器)。
"""

from __future__ import annotations

import json

import duckdb
import pytest

from check_isolation import run_mode, seed_tenants
from common import RESULTS, attach_lake, new_duck, reset_meta

OWN_TENANT_CASES = {"可见的表", "读本租户表", "写本租户表"}
# 锁定 + 租户库账号下仍放行、必须由网关白名单拦住的用例
GATEWAY_MUST_BLOCK = {"postgres_execute 在本租户元数据 schema 建表", "DETACH 本租户目录"}


def _load(name: str) -> dict:
    path = RESULTS / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"缺少 {name}.json,先按 README 跑对应脚本")
    return json.loads(path.read_text())


def _cases(mode: str) -> dict:
    return {c["case"]: c for c in _load("isolation")["isolation"][mode]}


def test_schema_per_tenant_in_one_database():
    """METADATA_SCHEMA 可行:同库两租户各一个 schema,属主是各自的库账号,每个空目录 29 张表 + 每张用户表 1 张。"""
    r = _load("isolation")["schema_per_tenant"]
    assert r["schemas"] == {"lake_t1": "df_lake_t1", "lake_t2": "df_lake_t2"}
    assert all(f["tables"] == 30 for f in r["footprint"].values())  # 各建了 1 张用户表
    assert _load("isolation")["separate_db_alternative"]["works"]


def test_recommended_mode_blocks_every_cross_tenant_attempt():
    """推荐模式下跨租户的尝试全部被拦;唯一放行的越权是改本租户自己的元数据,须由网关拦。"""
    cases = _cases("锁定+租户库账号(推荐)")
    for name, c in cases.items():
        assert c["allowed"] == (name in OWN_TENANT_CASES | GATEWAY_MUST_BLOCK), c
    assert json.loads(cases["可见的表"]["result"]) == [["lake.secret_t1"]]


def test_without_lockdown_other_tenant_files_are_readable():
    """不锁定时库账号挡不住文件层:直接读 B 的 Parquet 成功。锁定是必需的。"""
    assert _cases("未锁定+租户库账号")["直接读 B 的 Parquet 文件"]["allowed"]


def test_shared_admin_account_leaks_through_postgres_query_even_when_locked():
    """锁定挡不住 postgres_query/postgres_execute:库账号不分租户时可读写别人的元数据。每租户库账号是必需的。"""
    cases = _cases("锁定+共用管理员账号(对照)")
    assert cases["postgres_query 读 B 的元数据"]["allowed"]
    assert cases["postgres_execute 在 B 的 schema 建表"]["allowed"]
    tenant_role = _cases("锁定+租户库账号(推荐)")
    assert "permission denied" in tenant_role["postgres_query 读 B 的元数据"]["error"]


def test_connection_string_password_is_echoed_but_secret_is_not():
    r = _load("isolation")["credential_echo"]
    assert r == {"连接串带口令_报错回显口令": True, "META_SECRET_报错回显口令": False, "duckdb_secrets_默认脱敏": True}


def test_merge_time_travel_and_maintenance():
    t1 = _load("write_maintenance")["t1"]
    assert t1["merge_check"] == {"rows": 1_050_000, "fixed": 50_000, "dup_ids": 0}
    assert t1["upsert_without_pk"]["ok"] is False  # 无主键,ON CONFLICT 不可用,只能 MERGE INTO
    assert t1["time_travel"]["rows"] == 1_000_000 and t1["time_travel"]["fixed_rows"] == 0
    assert t1["time_travel"]["sum_matches_pre_merge"]
    assert t1["time_travel_after_expire"]["ok"] is False
    assert t1["data_unchanged_by_maintenance"]
    steps = {s["step"]: s for s in t1["steps"]}
    merged, small = steps["ducklake_merge_adjacent_files"], steps["50个小批次各1000行"]
    assert merged["live"]["data_files"] < small["live"]["data_files"]
    final = steps["ducklake_cleanup_old_files(全部)"]
    assert final["disk"]["files"] == final["live"]["data_files"] + final["live"]["delete_files"]


def test_small_inserts_are_inlined_into_catalog():
    extra = _load("write_maintenance")["t2_checkpoint"]["per_extra_table"]
    assert extra["parquet_files_added_by_5_row_inserts"] == 0
    assert extra["metadata_after"]["tables"] - extra["metadata_before"]["tables"] == extra["tables_added"]


def test_one_writer_one_reader_is_consistent():
    s1 = _load("concurrency")["S1_一写一读_60秒"]
    writer, reader = s1["roles"]
    assert writer["failed"] == 0 and writer["ok"] >= 55
    assert reader["reads"] > 0 and reader["inconsistent_reads"] == 0 and reader["batch_count_went_backwards"] == 0
    assert not reader["errors"]
    rr = reader["repeatable_read_in_txn"]
    assert rr["first"] == rr["second"]
    assert s1["check_rows_match_ok_batches"]


def test_two_concurrent_inserters_do_not_lose_batches():
    s2 = _load("concurrency")["S2_两进程同时插入同表_30秒"]
    assert all(r["failed"] == 0 for r in s2["roles"]), s2["roles"]
    assert s2["check_rows_match_ok_batches"]


def test_concurrent_updaters_conflict_but_never_lose_updates():
    s3 = _load("concurrency")["S3_两进程同时更新同表_20秒"]
    assert s3["check_no_lost_update"]
    assert sum(r["failed"] for r in s3["roles"]) > 0  # 更新同一文件会撞逻辑冲突,失败方需整笔重试


# ---------- 现场复验 ----------

@pytest.fixture
def two_sessions():
    reset_meta()
    a, b = new_duck(), new_duck()
    attach_lake(a, "t1")
    attach_lake(b, "t1")
    a.execute("CREATE TABLE lake.t (id BIGINT, v INT)")
    a.execute("INSERT INTO lake.t SELECT range, 0 FROM range(1000)")
    yield a, b
    a.close()
    b.close()


@pytest.mark.live
def test_live_interleaved_inserts_both_commit(two_sessions):
    a, b = two_sessions
    a.execute("BEGIN")
    a.execute("INSERT INTO lake.t SELECT range, 1 FROM range(1000, 2000)")
    b.execute("INSERT INTO lake.t SELECT range, 2 FROM range(2000, 3000)")
    a.execute("COMMIT")
    assert a.execute("SELECT count(*) FROM lake.t").fetchone()[0] == 3000


@pytest.mark.live
def test_live_interleaved_updates_on_same_file_later_commit_fails(two_sessions):
    a, b = two_sessions
    a.execute("BEGIN")
    a.execute("UPDATE lake.t SET v = 1 WHERE id < 10")
    b.execute("UPDATE lake.t SET v = 2 WHERE id >= 990")
    with pytest.raises(duckdb.Error, match="(?i)conflict"):
        a.execute("COMMIT")
    kept = a.execute("SELECT count(*) FILTER (WHERE v = 1), count(*) FILTER (WHERE v = 2) FROM lake.t").fetchone()
    assert kept == (0, 10)


@pytest.mark.live
def test_live_recommended_lockdown_matrix():
    reset_meta()
    seed_tenants()
    for c in run_mode(locked=True, as_admin=False):
        assert c["allowed"] == (c["case"] in OWN_TENANT_CASES | GATEWAY_MUST_BLOCK), c
