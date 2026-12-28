#!/usr/bin/env python3
"""设备维保测试数据生成器(17 §6.2;《10》§5.1)。

    python3 server/tests/fixtures/maintenance/generate.py --profile eval|s10k|s1m|s10m \
        --seed 20261216 --out <目录> [--load pg,mysql,mssql,lake,stub] [--verify] [--write-expected]

产出(`<目录>` 缺省 `server/tests/.data/<档>/`,被 .gitignore 忽略):`raw/`、`dwd/`、`dws/`、`src/`
下的 Parquet,`manifest.json`(档、种子、各表行数与校验和、生成器版本,不含本机路径),
eval 另有 `anomalies.json`、`problems.json`(评测金标准用)。

确定性:不读系统时钟;随机一律由种子按「表 + 列 + 行号」哈希派生;同一种子两次生成逐字节相同,
`--verify` 对 `expected/<档>.sha256` 校验(eval、s10k 每次提交,s1m、s10m 期闸门;17-10、G1-19)。
双租户:T1 用种子 20261216,T2 用「种子 + 1」并加 `--tenant T2`(17 §6.1)。
"""

# SQL 全由冻结词典与档参数拼成(不接外部输入),参数化不了表名与列名,故整文件放开 S608。
# ruff: noqa: S608

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from typing import Any

SERVER_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
)
if __package__ in (None, "") and os.environ.get("DF_GENERATE_REEXEC") != "1":
    # 当脚本跑:用 server/.venv 的解释器(有 DuckDB)、带 PYTHONPATH=server 重新执行一次,
    # 让 `tests.fixtures.maintenance` 可导入。不改 sys.path(分离守卫 R2,16:SEP-1.6)。
    venv_python = os.path.join(SERVER_DIR, ".venv", "bin", "python")
    python = venv_python if os.path.exists(venv_python) else sys.executable
    paths = [SERVER_DIR, *filter(None, os.environ.get("PYTHONPATH", "").split(os.pathsep))]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(paths), "DF_GENERATE_REEXEC": "1"}
    os.execve(python, [python, os.path.abspath(__file__), *sys.argv[1:]], env)  # noqa: S606

# 下面的导入须在上面换解释器、补 PYTHONPATH 之后
import duckdb  # noqa: E402

from tests.fixtures.maintenance import quirks  # noqa: E402
from tests.fixtures.maintenance.core import PROFILES, TODAY, Builder, Profile  # noqa: E402
from tests.fixtures.maintenance.output_guard import (  # noqa: E402
    OutputDirectoryError,
    reusable_outputs,
)
from tests.fixtures.maintenance.source import SourceTables  # noqa: E402

GENERATOR_VERSION = "1.0.0"
DEFAULT_SEED = 20261216
HERE = os.path.dirname(os.path.abspath(__file__))
EXPECTED_DIR = os.path.join(HERE, "expected")
DATA_DIR = os.path.join(SERVER_DIR, "tests", ".data")
# DuckDB 表 → 产出文件(公开名)。顺序即 manifest 里的顺序。
OUTPUTS = [
    ("erp_equipment", "raw.erp_equipment"),
    ("scada_readings", "raw.scada_readings"),
    ("equipment", "dwd.equipment"),
    ("work_order", "dwd.work_order"),
    ("maintenance_plan", "dwd.maintenance_plan"),
    ("spare_part_usage", "dwd.spare_part_usage"),
    ("equipment_daily", "dws.equipment_daily"),
]
ROW_GROUP = 100_000


def build(con: duckdb.DuckDBPyConnection, profile: Profile, seed: int) -> dict[str, Any]:
    """在连接里建好全部表;返回 eval 的异常、问题与源库表说明。"""
    b = Builder(con, profile, seed)
    b.equipment()
    b.work_orders(quirks.FIRST_FIX_MONTH if profile.quirks else None)
    if profile.quirks:
        quirks.apply_work_order_anomalies(con)
    b.spare_parts()
    if profile.quirks:
        quirks.apply_spare_part_anomalies(con)
    b.daily()
    if profile.quirks:
        quirks.apply_daily_anomalies(con)
    b.plans()
    if profile.quirks:
        quirks.apply_plan_anomalies(con)
    b.readings()
    extra: dict[str, Any] = {}
    if profile.quirks:
        extra["source_tables"] = SourceTables(con).build()
        extra["problems"] = quirks.apply_problems(con)
        extra["anomalies"] = quirks.anomalies_doc()
    return extra


def tables_present(con: duckdb.DuckDBPyConnection) -> list[tuple[str, str]]:
    have = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    out = [(t, pub) for t, pub in OUTPUTS if t in have]
    out += sorted((t, "src." + t[4:]) for t in have if t.startswith("src_"))
    return out


def export(con: duckdb.DuckDBPyConnection, out_dir: str) -> dict[str, dict[str, Any]]:
    """每张表写一个 Parquet(按 `_idx` 排序、去掉下划线列、固定行组大小,保证逐字节稳定)。"""
    tables: dict[str, dict[str, Any]] = {}
    for table, public in tables_present(con):
        layer, name = public.split(".")
        rel = f"{layer}/{name}.parquet"
        path = os.path.join(out_dir, layer, f"{name}.parquet")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cols = [
            r[0]
            for r in con.execute(
                "SELECT column_name FROM duckdb_columns() "
                "WHERE table_name = ? ORDER BY column_index",
                [table],
            ).fetchall()
        ]
        order = "_idx" if "_idx" in cols else ", ".join(c for c in cols if not c.startswith("_"))
        keep = ", ".join(c for c in cols if not c.startswith("_"))
        target = path.replace("'", "''")
        con.execute(
            f"COPY (SELECT {keep} FROM {table} ORDER BY {order}) TO '{target}' "
            f"(FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE {ROW_GROUP})"
        )
        rows = con.execute(f"SELECT count(*) FROM {table}").fetchone()
        tables[public] = {"file": rel, "rows": int(rows[0]) if rows else 0, "sha256": sha256(path)}
    return tables


def sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: str, doc: Any) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")


def generate(profile_name: str, seed: int, out_dir: str, tenant: str = "T1") -> dict[str, Any]:
    """生成一档数据到 `out_dir`(先确认并清掉原冻结产出);返回 manifest。"""
    profile = PROFILES[profile_name]
    previous = reusable_outputs(out_dir, EXPECTED_DIR)
    os.makedirs(out_dir, exist_ok=True)
    for rel in previous:
        os.remove(os.path.join(out_dir, rel))
    con = duckdb.connect()
    try:
        con.execute(f"SET threads = {min(4, os.cpu_count() or 1)}")
        extra = build(con, profile, seed)
        # 写 Parquet 单线程:多线程写出的行组切分随线程数变,内容相同而字节不同(实测 s10m)
        con.execute("SET threads = 1")
        tables = export(con, out_dir)
    finally:
        con.close()
    for key in ("anomalies", "problems"):
        if key in extra:
            write_json(os.path.join(out_dir, f"{key}.json"), extra[key])
    manifest = {
        "generator": "maintenance",
        "generator_version": GENERATOR_VERSION,
        "duckdb_version": duckdb.__version__,
        "profile": profile_name,
        "seed": seed,
        "tenant": tenant,
        "today": TODAY,
        "tables": tables,
        "source_tables": extra.get("source_tables", []),
        "anomalies": len(extra.get("anomalies", [])),
        "problems": len(extra.get("problems", [])),
    }
    write_json(os.path.join(out_dir, "manifest.json"), manifest)
    return manifest


def listing(out_dir: str) -> list[str]:
    """产出目录里受校验的文件(相对路径,排序);`stub/` 等装载块不在内。"""
    out = []
    for root, _, files in os.walk(out_dir):
        rel_root = os.path.relpath(root, out_dir)
        if rel_root.split(os.sep)[0] == "stub":
            continue
        for name in files:
            if name.endswith((".parquet", ".json")):
                out.append(os.path.normpath(os.path.join(rel_root, name)).replace(os.sep, "/"))
    return sorted(out)


def checksums(out_dir: str) -> str:
    return "".join(f"{sha256(os.path.join(out_dir, rel))}  {rel}\n" for rel in listing(out_dir))


def expected_path(profile: str) -> str:
    return os.path.join(EXPECTED_DIR, f"{profile}.sha256")


def _parse_sums(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if line:
            digest, rel = line.split(None, 1)
            out[rel] = digest
    return out


def verify(profile: str, out_dir: str) -> list[str]:
    """与 `expected/<档>.sha256` 比对;返回不一致的说明(空 = 一致)。"""
    with open(expected_path(profile), encoding="utf-8") as fh:
        want = _parse_sums(fh.read())
    got = _parse_sums(checksums(out_dir))
    diffs = [f"缺少 {k}" for k in sorted(set(want) - set(got))]
    diffs += [f"多出 {k}" for k in sorted(set(got) - set(want))]
    diffs += [f"不一致 {k}" for k in sorted(set(want) & set(got)) if want[k] != got[k]]
    return diffs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="设备维保测试数据生成器(17 §6.2)")
    parser.add_argument("--profile", required=True, choices=sorted(PROFILES))
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--out", help="产出目录;缺省 server/tests/.data/<档>")
    parser.add_argument("--tenant", choices=("T1", "T2"), default="T1")
    parser.add_argument("--load", default="", help="逗号分隔:pg,mysql,mssql,lake,stub")
    parser.add_argument("--stub-url", help="--load stub 时把装载块 POST 到这个控制接口")
    parser.add_argument("--verify", action="store_true", help="对 expected/<档>.sha256 校验")
    parser.add_argument("--write-expected", action="store_true", help="重写 expected/<档>.sha256")
    args = parser.parse_args(argv)
    if (args.verify or args.write_expected) and (args.seed != DEFAULT_SEED or args.tenant != "T1"):
        # expected/ 只登记缺省种子、T1 的产出(17 §6.2);别的种子没有可比的基准
        parser.error("--verify/--write-expected 只用于缺省种子与 --tenant T1")
    # Preserve the requested path components until the destination check has accepted them.
    out_dir = os.path.join(os.getcwd(), args.out or os.path.join(DATA_DIR, args.profile))
    started = time.monotonic()
    try:
        manifest = generate(args.profile, args.seed, out_dir, args.tenant)
    except OutputDirectoryError as exc:
        print(f"产出目录未通过保全检查:{exc};请使用新空目录", file=sys.stderr)
        return 1
    rows = sum(t["rows"] for t in manifest["tables"].values())
    print(
        f"生成 {args.profile}:{len(manifest['tables'])} 张表 {rows} 行,"
        f"{time.monotonic() - started:.1f} 秒"
    )
    status = 0
    if args.write_expected:
        with open(expected_path(args.profile), "w", encoding="utf-8") as fh:
            fh.write(checksums(out_dir))
        print(f"已写 expected/{args.profile}.sha256")
    if args.verify:
        diffs = verify(args.profile, out_dir)
        for line in diffs:
            print(f"校验失败:{line}", file=sys.stderr)
        print("校验和与 expected 一致" if not diffs else "校验和与 expected 不一致")
        status = 1 if diffs else 0
        if diffs:
            return status
    targets = [t for t in args.load.split(",") if t]
    if targets:
        from tests.fixtures.maintenance import loaders

        loaders.load_all(args.profile, out_dir, targets, args.tenant, args.stub_url)
    return status


if __name__ == "__main__":
    sys.exit(main())
