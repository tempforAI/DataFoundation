"""Keep known loader configuration failures ahead of local-only stub writes.

Only temporary s10k output is generated. Test connection environment keys are
removed before each case; no URL or database target is ever supplied or used.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fixtures.maintenance import generate as gen
from tests.fixtures.maintenance import loaders


@pytest.fixture(autouse=True)
def isolated_loader_configuration(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("DF_TEST_SRC_PG16_URL", "DF_TEST_SRC_MYSQL_URL", "DF_TEST_SRC_MSSQL_URL"):
        monkeypatch.delenv(name, raising=False)
    expected = {path: path.read_bytes() for path in Path(gen.EXPECTED_DIR).glob("*.sha256")}
    assert len(expected) == 4
    yield
    for path, frozen in expected.items():
        assert path.read_bytes() == frozen


def _assert_generated(out: Path) -> None:
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["profile"] == "s10k"
    assert manifest["seed"] == gen.DEFAULT_SEED
    assert manifest["tenant"] == "T1"
    assert manifest["tables"]
    assert all((out / table["file"]).is_file() for table in manifest["tables"].values())
    assert gen.verify("s10k", str(out)) == []


@pytest.mark.parametrize(
    ("targets", "expected_error"),
    [
        ("stub,pg", "没有 pg 连接串(变量 DF_TEST_SRC_PG16_URL)"),
        ("stub,mysql", "没有 mysql 连接串(变量 DF_TEST_SRC_MYSQL_URL)"),
        ("stub,mssql", "没有 mssql 连接串(变量 DF_TEST_SRC_MSSQL_URL)"),
        ("stub,lake", "湖仓装载需要 DuckLake 扩展,由 P1-07 的扩展锁提供;本环境未提供"),
        ("stub,mysql,pg", "没有 mysql 连接串(变量 DF_TEST_SRC_MYSQL_URL)"),
        ("stub,lake,pg", "湖仓装载需要 DuckLake 扩展,由 P1-07 的扩展锁提供;本环境未提供"),
    ],
    ids=["pg", "mysql", "mssql", "lake", "mysql-before-pg", "lake-before-pg"],
)
def test_known_configuration_error_precedes_all_local_stub_writes(
    tmp_path: Path,
    targets: str,
    expected_error: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "generated"
    with pytest.raises(loaders.LoadError) as caught:
        gen.main(["--profile", "s10k", "--out", str(out), "--verify", "--load", targets])
    captured = capsys.readouterr()

    assert str(caught.value) == expected_error
    assert captured.err == ""
    assert "校验和与 expected 一致" in captured.out
    _assert_generated(out)
    assert not (out / "stub").exists()
    assert not (out / "stub" / "extend-t1.json").exists()


@pytest.mark.parametrize("invalid_manifest", [False, True], ids=["missing", "invalid-json"])
def test_manifest_read_error_keeps_its_original_priority(
    tmp_path: Path, invalid_manifest: bool
) -> None:
    out = tmp_path / "manifest-only"
    out.mkdir()
    manifest = out / "manifest.json"
    if invalid_manifest:
        manifest.write_text("{", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            loaders.load_all("s10k", str(out), ["stub", "pg"])
        assert manifest.read_text(encoding="utf-8") == "{"
    else:
        with pytest.raises(FileNotFoundError):
            loaders.load_all("s10k", str(out), ["stub", "pg"])
        assert not manifest.exists()
    assert not (out / "stub").exists()


def test_valid_single_local_stub_target_retains_cli_behavior(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "local-stub"
    status = gen.main(["--profile", "s10k", "--out", str(out), "--verify", "--load", "stub"])
    captured = capsys.readouterr()

    assert status == 0
    assert captured.err == ""
    assert "校验和与 expected 一致" in captured.out
    _assert_generated(out)
    block = json.loads((out / "stub" / "extend-t1.json").read_text(encoding="utf-8"))
    assert len(block["extend"]) == 1
    records = block["extend"][0]["records"]
    assert set(records) == {"equipment", "work_order", "spare_part", "supplier"}
    assert all(isinstance(values, list) and values for values in records.values())


def test_default_generation_still_has_no_loader_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "generation-only"
    status = gen.main(["--profile", "s10k", "--out", str(out), "--verify"])
    captured = capsys.readouterr()

    assert status == 0
    assert captured.err == ""
    assert "校验和与 expected 一致" in captured.out
    _assert_generated(out)
    assert not (out / "stub").exists()
