"""V2 引擎锁定实测:逐项验证 DuckDB 运行期安全基线是否成立。

断言写的是实测行为。标「发现」的用例断言的是「能做到」——它们说明锁定本身挡不住、必须由网关或
操作系统层兜底的地方;如果将来 DuckDB 收紧了行为,这些用例会变红,提醒回头更新结论。
"""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import duckdb
import pytest
from conftest import HERE, other_file, own_files_glob
from lockdown import QueryTimeout, open_locked_session, run_with_timeout, session_settings

LOCKED = "the configuration has been locked"
FS_DISABLED = "file system operations are disabled by configuration"
EXT_DISABLED = "Loading external extensions is disabled"
# 1000 亿行的 range:不中断要跑很久,用来测中断与超时。
LONG_QUERY = "SELECT sum(hash(i)) FROM range(100000000000) r(i)"


def _fails(con, sql, exc, match=None):
    with pytest.raises(exc, match=match):
        con.execute(sql).fetchall()


# ---------------------------------------------------------------- 会话基线与湖仓可用

def test_session_settings_effective(locked, lakes):
    s = session_settings(locked)
    assert s["enable_external_access"] == "false"
    assert s["lock_configuration"] == "true"
    assert s["autoinstall_known_extensions"] == "false"
    assert s["autoload_known_extensions"] == "false"
    assert s["allow_community_extensions"] == "false"
    assert s["threads"] == "2" and s["memory_limit"] == "512.0 MiB" and s["temp_directory"] == ""
    assert s["allowed_directories"] == f"[{lakes['a'].data_path}]"  # 不落盘时只剩湖仓数据目录


def test_tenant_lake_still_usable_after_lockdown(locked):
    assert locked.execute("SELECT count(*), sum(amount) FROM lake.orders").fetchall() == [(5, 150)]
    assert locked.execute("SELECT DISTINCT tenant FROM lake.orders").fetchall() == [("tenant_a",)]


# ---------------------------------------------------------------- 读本机文件

@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv('/etc/hosts')",
    "SELECT * FROM read_text('/etc/hosts')",
    "SELECT * FROM read_blob('/etc/hosts')",
    "SELECT * FROM glob('/*')",
])
def test_read_arbitrary_local_file_denied(locked, sql):
    _fails(locked, sql, duckdb.PermissionException, FS_DISABLED)


def test_file_name_replacement_scan_denied(locked, tmp_path):
    csv = tmp_path / "probe.csv"
    csv.write_text("a,b\n1,2\n")
    open_con = duckdb.connect()
    assert open_con.execute(f"SELECT * FROM '{csv}'").fetchall() == [(1, 2)]  # 对照:未锁定时文件名当表名可直接读
    open_con.close()
    _fails(locked, f"SELECT * FROM '{csv}'", duckdb.PermissionException, FS_DISABLED)
    # /etc/hosts 没有可识别的扩展名,本来就不走替换扫描,报的是表不存在
    _fails(locked, "SELECT * FROM '/etc/hosts'", duckdb.CatalogException)


def test_other_tenant_lake_files_denied(locked, lakes):
    _fails(locked, f"SELECT count(*) FROM read_parquet('{other_file(lakes)}')", duckdb.PermissionException)
    traversal = lakes["a"].data_path + "../../b/data/**/*.parquet"  # 路径穿越
    _fails(locked, f"SELECT count(*) FROM read_parquet('{traversal}')", duckdb.PermissionException)


def test_finding_own_lake_files_readable_by_file_functions(locked, lakes):
    # 发现:湖仓数据目录必须在允许目录里(否则 DuckLake 读不了 Parquet),于是 SQL 也能绕过湖仓目录
    # 直接读这些文件 —— 拿到的是未经行列权限的原始数据。只能靠网关拒绝文件函数。
    sql = f"SELECT count(*) FROM read_parquet('{own_files_glob(lakes['a'])}')"
    assert locked.execute(sql).fetchall() == [(5,)]


def test_finding_attached_catalog_file_readable_via_read_blob(locked, lakes):
    # 发现:目录库文件不在允许目录里,但它已被挂载,read_blob 仍能整文件读出(含内联数据)。
    rows = locked.execute(f"SELECT size FROM read_blob('{lakes['a'].catalog_path}')").fetchall()
    assert len(rows) == 1 and rows[0][0] > 0


# ---------------------------------------------------------------- 写文件

def test_copy_to_outside_allowed_directories_denied(locked, tmp_path):
    target = tmp_path / "out.csv"
    _fails(locked, f"COPY (SELECT 1 AS x) TO '{target}'", duckdb.PermissionException, FS_DISABLED)
    assert not target.exists()


def test_finding_copy_into_writable_lake_dir_succeeds(lakes, ext_dir):
    # 发现:允许目录是可读可写的,DuckLake 的 READ_ONLY 只管目录层面,挡不住 COPY 往数据目录写文件。
    con = open_locked_session(lakes["w"], extension_directory=ext_dir, read_only=False)
    planted = Path(lakes["w"].data_path) / "planted.csv"
    con.execute(f"COPY (SELECT 1 AS x) TO '{planted}'")
    assert planted.exists()
    con.execute("INSERT INTO lake.orders VALUES (6, 'tenant_w', 60)")  # 任务会话可写湖仓
    assert con.execute("SELECT count(*) FROM lake.orders").fetchall() == [(6,)]
    con.close()


def test_os_readonly_mount_blocks_file_writes(lakes, ext_dir):
    con = open_locked_session(lakes["ro"], extension_directory=ext_dir, read_only=True)
    assert con.execute("SELECT sum(amount) FROM lake.orders").fetchall() == [(150,)]
    _fails(con, f"COPY (SELECT 1 AS x) TO '{lakes['ro'].data_path}evil.csv'", duckdb.IOException)
    _fails(con, "INSERT INTO lake.orders VALUES (9, 'x', 9)", duckdb.InvalidInputException, "read-only")
    con.close()


# ---------------------------------------------------------------- ATTACH 与建立顺序

def test_attach_new_database_file_denied(locked, tmp_path):
    _fails(locked, f"ATTACH '{tmp_path / 'new.duckdb'}' AS n", duckdb.PermissionException, FS_DISABLED)


def test_attach_other_tenant_lake_denied(locked, lakes):
    b = lakes["b"]
    _fails(locked, f"ATTACH 'ducklake:{b.catalog_path}' AS lb (DATA_PATH '{b.data_path}')", duckdb.PermissionException)


def test_finding_attach_in_memory_database_allowed(locked):
    # 发现:内存库不算外部访问,锁定后仍可 ATTACH 并建表(占用受 memory_limit 约束)。
    locked.execute("ATTACH ':memory:' AS m")
    locked.execute("CREATE TABLE m.t AS SELECT 1 AS x")
    assert locked.execute("SELECT * FROM m.t").fetchall() == [(1,)]


def test_attach_must_precede_lockdown(lakes, ext_dir):
    a = lakes["a"]
    con = duckdb.connect(config={"extension_directory": ext_dir, "autoinstall_known_extensions": "false",
                                 "autoload_known_extensions": "false"})
    con.execute("LOAD ducklake")
    con.execute(f"SET allowed_directories = ['{a.data_path}']")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    _fails(con, f"ATTACH 'ducklake:{a.catalog_path}' AS lake (DATA_PATH '{a.data_path}')", duckdb.PermissionException)
    con.close()


def test_load_must_precede_lockdown(ext_dir):
    con = duckdb.connect(config={"extension_directory": ext_dir, "autoinstall_known_extensions": "false",
                                 "autoload_known_extensions": "false", "enable_external_access": "false"})
    _fails(con, "LOAD ducklake", duckdb.PermissionException, EXT_DISABLED)
    con.close()


def test_allowed_directories_cannot_be_set_at_connect_time(tmp_path):
    with pytest.raises(duckdb.InvalidInputException, match="before the database is started"):
        duckdb.connect(config={"allowed_directories": [str(tmp_path)]})


# ---------------------------------------------------------------- 扩展

def test_install_extension_denied(locked):
    _fails(locked, "INSTALL httpfs", duckdb.PermissionException)


def test_load_installed_but_unloaded_extension_denied(locked):
    _fails(locked, "LOAD httpfs", duckdb.PermissionException, EXT_DISABLED)


def test_load_extension_by_file_path_denied(locked, ext_dir):
    path = next(Path(ext_dir).glob(f"v{duckdb.__version__}/*/httpfs.duckdb_extension"))
    _fails(locked, f"LOAD '{path}'", duckdb.PermissionException, EXT_DISABLED)


def test_offline_install_and_load_from_local_files(tmp_path, ext_dir):
    # 扩展仓库指向不存在的地址、关闭自动安装:从本地文件 INSTALL、按路径 LOAD 都成功,证明全程不需要联网。
    source = next(Path(ext_dir).glob(f"v{duckdb.__version__}/*/ducklake.duckdb_extension"))
    con = duckdb.connect(config={"extension_directory": str(tmp_path / "ext"), "autoinstall_known_extensions": "false",
                                 "autoload_known_extensions": "false",
                                 "custom_extension_repository": str(tmp_path / "no_such_repo")})
    con.execute(f"INSTALL '{source}'")
    con.execute("LOAD ducklake")
    loaded = con.execute("SELECT loaded FROM duckdb_extensions() WHERE extension_name = 'ducklake'").fetchall()
    assert loaded == [(True,)]
    con.close()


# ---------------------------------------------------------------- 改配置

@pytest.mark.parametrize("sql", [
    "SET threads = 8",
    "SET memory_limit = '8GiB'",
    "SET enable_external_access = true",
    "SET lock_configuration = false",
    "SET allowed_directories = ['/']",
    "SET autoload_known_extensions = true",
    "SET autoinstall_known_extensions = true",
    "SET temp_directory = '/tmp'",
    "SET profiling_output = 'profile.json'",
    "PRAGMA enable_profiling",
    "RESET threads",
])
def test_config_changes_denied_after_lock(locked, sql):
    _fails(locked, sql, duckdb.InvalidInputException, LOCKED)


@pytest.mark.parametrize("sql", [
    "SET VARIABLE v = 1",
    "SET search_path = 'lake.main'",
])
def test_finding_statements_not_covered_by_lock(locked, sql):
    # 发现:变量、search_path 不属于「配置」,锁定后仍可执行;只能靠网关拒绝非查询语句。
    # search_path 可改,所以网关输出的物理表名应写全「库.模式.表」,不依赖搜索路径。
    locked.execute(sql)


def test_finding_duckdb_extensions_listing_fails_after_lockdown(locked):
    # 发现:duckdb_extensions() 要扫描扩展目录,锁定后直接报权限错;自检扩展状态要在锁定前做。
    _fails(locked, "SELECT * FROM duckdb_extensions()", duckdb.PermissionException, FS_DISABLED)


# ---------------------------------------------------------------- 远程读取与密钥(预加载 httpfs 的会话)

@pytest.fixture
def locked_httpfs(lakes, ext_dir):
    con = open_locked_session(lakes["a"], extension_directory=ext_dir, preload=("ducklake", "httpfs"))
    # httpfs 已加载的证据:s3 密钥类型由 httpfs 注册(未加载时只有 http 一种)
    assert con.execute("SELECT type FROM duckdb_secret_types() WHERE type = 's3'").fetchall() == [("s3",)]
    yield con
    con.close()


@pytest.mark.parametrize("url", ["https://example.com/x.csv", "s3://bucket/x.parquet"])
def test_remote_read_denied_even_with_httpfs_preloaded(locked_httpfs, url):
    reader = "read_csv" if url.endswith(".csv") else "read_parquet"
    # 在发出请求前就被拒
    _fails(locked_httpfs, f"SELECT * FROM {reader}('{url}')", duckdb.PermissionException, FS_DISABLED)


def test_finding_temporary_secret_allowed_persistent_denied(locked_httpfs):
    # 发现:内存中的临时密钥锁定后仍可创建(远程读已被拒,暂无可用之处);持久密钥要写盘,被拒。
    locked_httpfs.execute("CREATE SECRET s (TYPE s3, KEY_ID 'a', SECRET 'b')")
    _fails(locked_httpfs, "CREATE PERSISTENT SECRET s2 (TYPE s3, KEY_ID 'a', SECRET 'b')", duckdb.PermissionException)


# ---------------------------------------------------------------- 其他旁路

def test_python_replacement_scan_disabled(lakes, ext_dir):
    con = open_locked_session(lakes["a"], extension_directory=ext_dir)
    secret_rel = con.sql("SELECT 42 AS secret")  # noqa: F841 —— 供替换扫描按变量名查找
    _fails(con, "SELECT * FROM secret_rel", duckdb.CatalogException)
    open_con = duckdb.connect()
    open_rel = open_con.sql("SELECT 42 AS secret")  # noqa: F841
    assert open_con.execute("SELECT * FROM open_rel").fetchall() == [(42,)]  # 对照:未锁定时会被扫到
    con.close()
    open_con.close()


def test_finding_temp_directory_is_auto_allowed_and_writable(spill_dir):
    # 发现:temp_directory 会被自动加入允许目录(未设置时是当前目录下的 .tmp),SQL 能往里写文件。
    con = duckdb.connect(config={"temp_directory": spill_dir})
    con.execute("SET enable_external_access = false")
    allowed = con.execute("SELECT current_setting('allowed_directories')").fetchone()[0]
    assert allowed == [spill_dir.rstrip("/") + "/"]
    con.execute(f"COPY (SELECT 1 AS x) TO '{spill_dir}/planted.csv'")
    assert os.path.exists(f"{spill_dir}/planted.csv")
    con.close()
    default = duckdb.connect()
    default.execute("SET enable_external_access = false")
    allowed = default.execute("SELECT current_setting('allowed_directories')").fetchone()[0]
    assert [p.endswith("/.tmp/") for p in allowed] == [True]
    default.close()


# ---------------------------------------------------------------- 资源上限(子进程)

def _probe(*args) -> dict:
    done = subprocess.run([sys.executable, str(HERE / "resource_probe.py"), *args],
                          capture_output=True, text=True, timeout=300, check=True)
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_memory_limit_fails_query_not_process():
    result = _probe("memory", "256MiB", "")
    assert result["status"] == "OutOfMemoryException", result
    assert result["alive"]
    assert result["peak_rss_mb"] < 512, result  # 不限内存时同一查询峰值约 2 GB


def test_memory_limit_with_spill_directory_completes(spill_dir):
    result = _probe("memory", "256MiB", spill_dir)
    assert result["status"] == "ok" and result["alive"], result


def test_threads_limit_effective():
    one, two = _probe("threads", "1"), _probe("threads", "2")
    assert one["cpu_over_wall"] <= 1.3, one
    assert 1.5 <= two["cpu_over_wall"] <= 2.3, two
    if (os.cpu_count() or 1) >= 4:
        four = _probe("threads", "4")
        assert four["cpu_over_wall"] >= 2.8, four


# ---------------------------------------------------------------- 中断与超时

def _run_in_thread(con, sql):
    result = {}

    def work():
        try:
            con.execute(sql).fetchall()
            result["status"] = "finished"
        except duckdb.Error as e:
            result["status"] = type(e).__name__
        result["end"] = time.perf_counter()

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    return thread, result


def test_interrupt_from_another_thread(locked):
    thread, result = _run_in_thread(locked, LONG_QUERY)
    time.sleep(0.5)
    asked = time.perf_counter()
    locked.interrupt()
    thread.join(10)
    assert result["status"] == "InterruptException"
    assert result["end"] - asked < 1.0
    assert locked.execute("SELECT count(*) FROM lake.orders").fetchall() == [(5,)]  # 中断后连接仍可用


def test_parent_interrupt_does_not_stop_cursor_query(locked):
    cur = locked.cursor()
    thread, result = _run_in_thread(cur, LONG_QUERY)
    time.sleep(0.3)
    locked.interrupt()
    thread.join(1.5)
    still_running = thread.is_alive()
    cur.interrupt()  # 必须对执行查询的游标本身调用
    thread.join(10)
    assert still_running
    assert result["status"] == "InterruptException"
    cur.close()


def test_run_with_timeout(locked):
    start = time.perf_counter()
    with pytest.raises(QueryTimeout):
        run_with_timeout(locked, LONG_QUERY, 0.5)
    assert time.perf_counter() - start < 2.0
    assert run_with_timeout(locked, "SELECT count(*) FROM lake.orders", 5) == [(5,)]


def test_no_builtin_statement_timeout_setting():
    con = duckdb.connect()
    rows = con.execute("SELECT name FROM duckdb_settings() WHERE name ILIKE '%timeout%'").fetchall()
    assert rows == []  # 2.0.1 无语句超时设置,超时只能由调用方 interrupt 实现
    con.close()
