"""V3 资源与性能实测的公共部分:测试库连接参数、DuckDB 会话构造、内存采样、分位数、机器信息。

只服务于实测脚本,不是产品代码。所有路径相对本目录(脚本内部按本文件位置解析),
输出里不出现本机绝对路径。
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import threading
import time
from pathlib import Path

import duckdb
import psutil

HERE = Path(__file__).resolve().parent
WORK = HERE / "work"
DATA = WORK / "data"
TMP = WORK / "tmp"
EXT_DIR = WORK / "duckdb_ext"
RESULTS = HERE / "results"

# 测试库连接参数:明显的测试口令,仅用于本机 Docker 实测容器,不是任何真实环境的凭证。
PG = dict(host="127.0.0.1", port=56432, admin_user="postgres", admin_password="dfpoc_test_only")
MY = dict(host="127.0.0.1", port=53306, admin_user="root", admin_password="dfpoc_test_only")
# 模拟「客户提供的只读账号」:只授予 SELECT。
READER = dict(user="df_reader", password="dfpoc_reader_test_only")
PG_SRC_DB = "src_crm"
MY_SRC_DB = "shop"

EXTENSIONS = ("postgres", "mysql", "ducklake")


def rel(p: Path | str) -> str:
    """把路径转成相对本目录的写法,避免结果文件里出现本机绝对路径。"""
    return os.path.relpath(Path(p).resolve(), HERE)


def pg_reader_dsn(db: str = PG_SRC_DB) -> str:
    return (f"host={PG['host']} port={PG['port']} dbname={db} "
            f"user={READER['user']} password={READER['password']}")


def my_reader_dsn(db: str = MY_SRC_DB) -> str:
    return (f"host={MY['host']} port={MY['port']} database={db} "
            f"user={READER['user']} password={READER['password']}")


def ensure_extensions() -> None:
    """首次运行把扩展装到 work/duckdb_ext(需联网);之后全部离线 LOAD。"""
    EXT_DIR.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(f"SET extension_directory='{EXT_DIR}'")
    installed = {r[0] for r in con.execute(
        "select extension_name from duckdb_extensions() where installed").fetchall()}
    for ext in EXTENSIONS:
        name = {"postgres": "postgres_scanner", "mysql": "mysql_scanner"}.get(ext, ext)
        if name not in installed:
            con.execute(f"INSTALL {ext}")
    con.close()


def new_duck(threads: int | None = None, memory_limit: str | None = None,
             load: tuple[str, ...] = EXTENSIONS, temp_dir: Path | None = None) -> duckdb.DuckDBPyConnection:
    """新建一个进程内 DuckDB 实例(内存库),按方案基线关闭自动安装/自动加载。

    threads / memory_limit 为 None 时保留 DuckDB 默认(线程=逻辑核数,内存=物理内存 80%)。
    """
    con = duckdb.connect(config={
        "extension_directory": str(EXT_DIR),
        "autoinstall_known_extensions": False,
        "autoload_known_extensions": False,
    })
    # 先 LOAD 再降线程:实测 LOAD 耗时随线程数增加而下降(2 线程约 115ms/个,10 线程约 37ms/个,
    # 见 RESULT.md「新建 vs 复用」),先降线程会让每个新实例多花一两百毫秒。
    for ext in load:
        con.execute(f"LOAD {ext}")
    if threads is not None:
        con.execute(f"SET threads={threads}")
    if memory_limit is not None:
        con.execute(f"SET memory_limit='{memory_limit}'")
    # 溢出目录一律落 work/tmp,默认值 .tmp 会落到当前工作目录
    temp_dir = temp_dir or TMP
    temp_dir.mkdir(parents=True, exist_ok=True)
    con.execute(f"SET temp_directory='{temp_dir}'")
    return con


class RssSampler:
    """后台线程按固定间隔采样某进程 RSS(及可选目录体积),记峰值。

    RSS 是操作系统视角的常驻内存,含 Python 解释器与分配器缓存,比 DuckDB 自身统计偏大,
    方案估算容器内存时用的正是这个口径。
    """

    def __init__(self, pid: int | None = None, interval: float = 0.005, watch_dir: Path | None = None):
        self.proc = psutil.Process(pid or os.getpid())
        self.interval = interval
        self.watch_dir = watch_dir
        self.peak = 0
        self.peak_dir_bytes = 0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _dir_bytes(self) -> int:
        if not self.watch_dir or not self.watch_dir.exists():
            return 0
        total = 0
        for root, _, files in os.walk(self.watch_dir):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except FileNotFoundError:
                    pass  # 溢出文件随时可能被删,采样时消失属正常
        return total

    def _run(self) -> None:
        n = 0
        while not self._stop.is_set():
            self.peak = max(self.peak, self.proc.memory_info().rss)
            # 目录遍历较重,每 10 次采样做一次
            if self.watch_dir and n % 10 == 0:
                self.peak_dir_bytes = max(self.peak_dir_bytes, self._dir_bytes())
            n += 1
            time.sleep(self.interval)

    def __enter__(self) -> "RssSampler":
        self.peak = self.proc.memory_info().rss
        self._t.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._t.join()
        self.peak = max(self.peak, self.proc.memory_info().rss)
        if self.watch_dir:
            self.peak_dir_bytes = max(self.peak_dir_bytes, self._dir_bytes())


def rss_mb(pid: int | None = None) -> float:
    return psutil.Process(pid or os.getpid()).memory_info().rss / 2**20


def pct(values: list[float], p: float) -> float:
    """最近秩法分位数(样本少时不插值,p95 在 20 个样本里取第 19 个)。"""
    if not values:
        raise ValueError("空样本无法求分位数")
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(-(-p * len(s) // 100)) - 1))
    return s[k]


def summarize(times: list[float]) -> dict:
    return {"n": len(times), "p50_s": round(pct(times, 50), 4), "p95_s": round(pct(times, 95), 4),
            "max_s": round(max(times), 4), "min_s": round(min(times), 4)}


def _cgroup_limits() -> dict:
    """容器内运行时记录 cgroup v2 的 CPU / 内存配额(宿主机运行时为空)。"""
    out = {}
    for key, f in (("cpu.max", "/sys/fs/cgroup/cpu.max"), ("memory.max", "/sys/fs/cgroup/memory.max")):
        if Path(f).exists():
            out[key] = Path(f).read_text().strip()
    return out


def machine_info(with_extensions: bool = True) -> dict:
    if platform.system() == "Darwin":
        cpu = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        os_name = "macOS " + platform.mac_ver()[0]
    else:
        cpu = next((ln.split(":", 1)[1].strip() for ln in Path("/proc/cpuinfo").read_text().splitlines()
                    if ln.startswith("model name")), platform.processor())
        os_name = platform.platform()
    con = new_duck(load=EXTENSIONS if with_extensions else ())
    exts = {r[0]: r[1] for r in con.execute(
        "select extension_name, extension_version from duckdb_extensions() where loaded").fetchall()}
    con.close()
    # DuckDB 在本环境下的默认线程数与内存上限(容器里可看出是否感知 cgroup 配额)
    probe = duckdb.connect()
    threads, mem = probe.execute(
        "select current_setting('threads')::VARCHAR, current_setting('memory_limit')").fetchone()
    probe.close()
    defaults = {"threads": threads, "memory_limit": mem}
    return {
        "cpu": cpu,
        "logical_cores": psutil.cpu_count(logical=True),
        "physical_cores": psutil.cpu_count(logical=False),
        "memory_gb": round(psutil.virtual_memory().total / 2**30, 1),
        "os": os_name,
        "arch": platform.machine(),
        "python": platform.python_version(),
        "duckdb": duckdb.__version__,
        "extensions": {k: v for k, v in exts.items() if k in ("postgres_scanner", "mysql_scanner", "ducklake")},
        "duckdb_defaults": defaults,
        "cgroup": _cgroup_limits(),
    }


def save_result(name: str, payload: dict) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{name}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return path


def load_result(name: str) -> dict:
    path = RESULTS / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"缺少实测结果 {rel(path)},先按 README 跑对应 bench 脚本")
    return json.loads(path.read_text())
