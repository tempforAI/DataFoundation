"""设备维保数据生成器:确定性、校验和、产出不进 git、合成敏感值合法、装载块可进样例主程序桩。

验收:17:17-10(eval、s10k 两次生成与 expected/ 一致;s1m、s10m 校验一致;产出不在 git 已跟踪文件里)、
17:G1-19(四档校验和与 expected/ 一致)。s1m、s10m 本该只在期闸门校验(17-10),这里每次 L1 都跑
(合计约 10 秒),比卡片要求更严,不另设期闸门步骤。
"""

from __future__ import annotations

import filecmp
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from tests.fixtures.maintenance import generate as gen
from tests.fixtures.maintenance import loaders
from tests.fixtures.maintenance.core import load_dict
from tests.stubs.zens_stub import StubConfig, ZensStub, default_seed, ids
from tests.stubs.zens_stub.state import stable_id
from tests.support.clock import FrozenClock

REPO = Path(gen.SERVER_DIR).parent


def _make(profile: str, out: Path, seed: int = gen.DEFAULT_SEED, tenant: str = "T1") -> Path:
    gen.generate(profile, seed, str(out), tenant)
    return out


@pytest.fixture(scope="module")
def eval_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _make("eval", tmp_path_factory.mktemp("eval"))


# ---------------------------------------------------------------- 校验和(17-10、G1-19)


@pytest.mark.req("17:17-10")
@pytest.mark.req("17:G1-19")
@pytest.mark.parametrize("profile", ["eval", "s10k"])
def test_two_generations_identical_and_match_expected(
    profile: str, tmp_path: Path, eval_dir: Path
) -> None:
    first = eval_dir if profile == "eval" else _make(profile, tmp_path / "a")
    second = _make(profile, tmp_path / "b")
    files = gen.listing(str(first))
    assert files == gen.listing(str(second))
    match, mismatch, errors = filecmp.cmpfiles(first, second, files, shallow=False)
    assert (mismatch, errors) == ([], [])
    assert gen.verify(profile, str(first)) == []
    assert gen.verify(profile, str(second)) == []


@pytest.mark.req("17:17-10")
@pytest.mark.req("17:G1-19")
@pytest.mark.parametrize("profile", ["s1m", "s10m"])
def test_large_profiles_match_expected(profile: str, tmp_path: Path) -> None:
    out = _make(profile, tmp_path / profile)
    assert gen.verify(profile, str(out)) == []


def test_verify_reports_drift(tmp_path: Path) -> None:
    """反例:改一个字节、多一个文件,校验都要报出来(防止校验本身形同虚设)。"""
    out = _make("s10k", tmp_path / "s10k")
    target = out / "dwd" / "equipment.parquet"
    data = bytearray(target.read_bytes())
    data[len(data) // 2] ^= 0xFF
    target.write_bytes(bytes(data))
    (out / "dwd" / "extra.parquet").write_bytes(b"x")
    assert gen.verify("s10k", str(out)) == [
        "多出 dwd/extra.parquet",
        "不一致 dwd/equipment.parquet",
    ]


def test_other_seed_and_tenant_t2_differ(tmp_path: Path) -> None:
    """T2 用「种子 + 1」(17 §6.1):内容与 T1 不同,清单写明租户与种子。"""
    out = _make("s10k", tmp_path / "t2", seed=gen.DEFAULT_SEED + 1, tenant="T2")
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert (manifest["tenant"], manifest["seed"]) == ("T2", gen.DEFAULT_SEED + 1)
    assert gen.verify("s10k", str(out)) != []


def test_cli_refuses_expected_for_other_seed(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        gen.main(["--profile", "s10k", "--seed", "1", "--out", str(tmp_path), "--verify"])


# ---------------------------------------------------------------- 产出不进 git(17-10)


@pytest.mark.req("17:17-10")
def test_generated_data_not_tracked() -> None:
    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, check=False)

    assert git("check-ignore", "-q", "server/tests/.data/eval/manifest.json").returncode == 0
    tracked = git("ls-files", "server/tests/.data", "*.parquet").stdout.split()
    assert tracked == []
    assert gen.DATA_DIR == str(REPO / "server" / "tests" / ".data")


def test_manifest_has_no_local_paths(eval_dir: Path) -> None:
    text = (eval_dir / "manifest.json").read_text(encoding="utf-8")
    assert str(eval_dir) not in text
    manifest = json.loads(text)

    def strings(node: Any) -> list[str]:
        if isinstance(node, dict):
            return [s for v in node.values() for s in strings(v)]
        if isinstance(node, list):
            return [s for v in node for s in strings(v)]
        return [node] if isinstance(node, str) else []

    assert not [s for s in strings(manifest) if s.startswith("/") or ":\\" in s]
    con = duckdb.connect()
    for public, info in manifest["tables"].items():
        assert not os.path.isabs(info["file"]), public
        row = con.execute(
            "SELECT count(*) FROM read_parquet(?)", [str(eval_dir / info["file"])]
        ).fetchone()
        assert row is not None and row[0] == info["rows"], public


# ---------------------------------------------------------------- 数据内容(《10》§5.1)


def test_eval_has_anomalies_and_problems(eval_dir: Path) -> None:
    anomalies = json.loads((eval_dir / "anomalies.json").read_text(encoding="utf-8"))
    problems = json.loads((eval_dir / "problems.json").read_text(encoding="utf-8"))
    assert [a["id"] for a in anomalies] == [f"A{n:02d}" for n in range(1, 21)]
    assert [p["id"] for p in problems] == [f"P{n:02d}" for n in range(1, 16)]
    # P06 是表级的新鲜度问题(没有逐行键),其余问题都给出被污染的行键
    assert all(p["keys"] for p in problems if p["id"] != "P06")
    latest = duckdb.connect().execute(
        "SELECT max(read_at) < TIMESTAMPTZ '2026-12-12 16:00:00+00' FROM read_parquet(?)",
        [str(eval_dir / "raw" / "scada_readings.parquet")],
    )
    assert latest.fetchone() == (True,)


def test_no_internal_columns_exported(eval_dir: Path) -> None:
    con = duckdb.connect()
    for rel in gen.listing(str(eval_dir)):
        if rel.endswith(".parquet"):
            sql = "SELECT name FROM parquet_schema(?) WHERE num_children IS NULL"
            cols = [r[0] for r in con.execute(sql, [str(eval_dir / rel)]).fetchall()]
            assert not [c for c in cols if c.startswith("_")], rel


def _id_ok(s: str) -> bool:
    weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
    total = sum(int(ch) * w for ch, w in zip(s[:17], weights, strict=True))
    return len(s) == 18 and "10X98765432"[total % 11] == s[17]


def _luhn_ok(s: str) -> bool:
    digits = [int(c) for c in reversed(s)]
    total = sum(d if i % 2 == 0 else (d * 2 - 9 if d > 4 else d * 2) for i, d in enumerate(digits))
    return s.isdigit() and total % 10 == 0


def _sensitive_columns(kind: str) -> list[tuple[str, str]]:
    spec = load_dict("source_tables")
    return [
        (t["name"], col[0])
        for t in spec["tables"]
        for col in t["columns"]
        if col[1].split("?")[0] == kind
    ]


def test_synthetic_sensitive_values_are_valid(eval_dir: Path) -> None:
    """合成身份证号校验位正确、出生 1901–1910;卡号过 Luhn、前缀是虚构段(17 §6.1)。"""
    con = duckdb.connect()
    ident = load_dict("identity")

    def values(table: str, col: str) -> list[str]:
        cur = con.execute(
            "SELECT * FROM read_parquet(?)", [str(eval_dir / "src" / f"{table}.parquet")]
        )
        k = [d[0] for d in cur.description].index(col)
        return [str(r[k]) for r in cur.fetchall() if r[k] is not None]

    ids_cols, cards = _sensitive_columns("idcard"), _sensitive_columns("card")
    assert ids_cols and cards
    for table, col in ids_cols:
        got = values(table, col)
        assert got and all(_id_ok(v) and "1901" <= v[6:10] <= "1910" for v in got), (table, col)
    for table, col in cards:
        got = values(table, col)
        assert got and all(_luhn_ok(v) and v.startswith(ident["card_prefix"]) for v in got)


def test_check_digit_helpers_reject_bad_values() -> None:
    assert _id_ok("11010519491231002X") and not _id_ok("110105194912310021")
    assert _luhn_ok("4539578763621486") and not _luhn_ok("4539578763621487")


# ---------------------------------------------------------------- 装载(去处约束、桩装载块)


def test_load_targets_follow_profile_table(eval_dir: Path) -> None:
    with pytest.raises(loaders.LoadError, match="P1-07"):
        loaders.load_all("eval", str(eval_dir), ["lake"])
    with pytest.raises(loaders.LoadError, match="不装 mssql"):
        loaders.load_all("s10m", str(eval_dir), ["mssql"])
    with pytest.raises(loaders.LoadError, match="不装 stub"):
        loaders.load_all("s1m", str(eval_dir), ["stub"])
    with pytest.raises(loaders.LoadError, match="连接串"):
        loaders.load_all("eval", str(eval_dir), ["pg"], dsns={"pg": ""})


def test_stub_block_refuses_non_loopback(eval_dir: Path) -> None:
    with pytest.raises(loaders.LoadError, match="回环"):
        loaders.load_all("eval", str(eval_dir), ["stub"], stub_url="http://10.0.0.5:9")


def test_stub_block_loads_into_stub(eval_dir: Path) -> None:
    result: dict[str, Any] = loaders.load_all("eval", str(eval_dir), ["stub"])["stub"]
    assert result["records"] == {
        "equipment": 120,
        "work_order": 18000,
        "spare_part": 40,
        "supplier": 8,
    }
    block = json.loads((eval_dir / result["file"]).read_text(encoding="utf-8"))
    stub = ZensStub(FrozenClock(datetime(2026, 12, 16, tzinfo=UTC)), StubConfig())
    stub.load(default_seed())
    stub.load(block, replace=False)
    tenant = stub.tenants[ids()["T1"]]
    orders = tenant.records["work_order"]
    equipment = tenant.records["equipment"]
    assert len(equipment) == 120 and len(orders) == 18000 + 3  # 缺省种子的 R1–R3 仍在
    linked = [r for r in orders.values() if r.links]
    assert linked and all(r.links["work_order_equipment"] in equipment for r in linked)
    first = orders[stable_id("T1", "work_order", "WO0000001")]
    assert first.created_at.isoformat() == "2024-12-31T17:42:09+00:00"  # 本地 01:42 = UTC 前一日
    assert not any(rel.startswith("stub/") for rel in gen.listing(str(eval_dir)))
