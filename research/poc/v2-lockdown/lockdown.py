"""DuckDB 锁定会话(技术实测用,不是产品代码)。

职责:按实测得出的顺序建立一个「只能碰本租户湖仓」的 DuckDB 会话,并提供按超时中断查询的执行函数。
对应方案:《02-总体架构》第 9 节「DuckDB 运行期安全基线」。

建立顺序(每一步为什么在这个位置,见 RESULT.md):
  1. 连接时:指定预装扩展目录,关闭自动安装 / 自动加载,定资源上限与落盘目录
  2. LOAD 预装扩展      —— 关闭外部访问后再也加载不了
  3. ATTACH 租户湖仓    —— 锁定后再挂载会失败(DuckLake 要访问密钥目录)
  4. allowed_directories 只放湖仓数据目录 —— 连接参数里设不了,只能连上后 SET
  5. enable_external_access = false
  6. lock_configuration = true —— 最后一步,之后任何 SET 都被拒
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

import duckdb


@dataclass(frozen=True)
class Lake:
    """一个租户湖仓:DuckLake 目录库文件 + 数据目录(绝对路径,数据目录以 / 结尾)。"""

    catalog_path: str
    data_path: str


class QueryTimeout(Exception):
    """查询超过时限被中断。"""


def _lit(value: str) -> str:
    # 路径由服务端配置给出,不来自用户;仍按 SQL 字面量转义,避免路径里带引号时拼坏语句。
    return "'" + value.replace("'", "''") + "'"


def open_locked_session(
    lake: Lake,
    *,
    extension_directory: str,
    memory_limit: str = "512MiB",
    threads: int = 2,
    temp_directory: str = "",
    read_only: bool = True,
    preload: tuple[str, ...] = ("ducklake",),
) -> duckdb.DuckDBPyConnection:
    """建立锁定会话,湖仓挂载为 lake。

    参数:
        lake: 本租户湖仓。
        extension_directory: 预装扩展目录(镜像内只读目录)。
        memory_limit / threads: 资源上限,作用于整个数据库实例(本连接及其游标共享)。
        temp_directory: 落盘目录。空字符串 = 不落盘,超内存直接报错;非空时该目录会被 DuckDB
            自动加入允许目录(可读写),因此应是本租户专用目录。
        read_only: 湖仓只读挂载(查询会话用 True;同步、建模任务会话用 False)。
        preload: 需要预先加载的扩展。
    返回:已锁定的连接。
    异常:任一步失败直接抛出 duckdb 异常,不返回半锁定的连接。
    """
    con = duckdb.connect(":memory:", config={
        "extension_directory": extension_directory,
        "autoinstall_known_extensions": "false",
        "autoload_known_extensions": "false",
        "allow_community_extensions": "false",
        "memory_limit": memory_limit,
        "threads": str(threads),
        "temp_directory": temp_directory,
    })
    try:
        for name in preload:
            con.execute(f"LOAD {name}")
        mode = ", READ_ONLY" if read_only else ""
        con.execute(f"ATTACH {_lit('ducklake:' + lake.catalog_path)} AS lake "
                    f"(DATA_PATH {_lit(lake.data_path)}{mode})")
        con.execute(f"SET allowed_directories = [{_lit(lake.data_path)}]")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
    except Exception:
        con.close()
        raise
    return con


def run_with_timeout(con: duckdb.DuckDBPyConnection, sql: str, seconds: float) -> list[tuple]:
    """在独立游标上执行 sql,超时则中断并抛 QueryTimeout。

    DuckDB 2.0.1 没有语句超时设置,只能由调用方另起计时器调用 interrupt()。
    实测:父连接的 interrupt() 中断不了游标上的查询,必须对执行查询的那个游标调用;
    所以每条查询用一个专用游标,计时器只绑这个游标,用完即关,迟到的中断不会误伤下一条查询。
    """
    cur = con.cursor()
    fired = threading.Event()

    def _interrupt() -> None:
        fired.set()
        try:
            cur.interrupt()
        except duckdb.ConnectionException:
            pass  # 竞态:查询刚结束、游标已关闭,此时无可中断,属预期

    timer = threading.Timer(seconds, _interrupt)
    timer.start()
    try:
        return cur.execute(sql).fetchall()
    except duckdb.InterruptException as e:
        if fired.is_set():
            raise QueryTimeout(f"查询超过 {seconds} 秒被中断") from e
        raise
    finally:
        timer.cancel()
        cur.close()


def session_settings(con: duckdb.DuckDBPyConnection) -> dict:
    """读出与安全基线相关的设置,用于自检与审计。"""
    names = ("enable_external_access", "lock_configuration", "autoinstall_known_extensions",
             "autoload_known_extensions", "allow_community_extensions", "allowed_directories",
             "memory_limit", "threads", "temp_directory")
    rows = con.execute(
        "SELECT name, value FROM duckdb_settings() WHERE name IN (" + ", ".join(_lit(n) for n in names) + ")"
    ).fetchall()
    return dict(rows)
