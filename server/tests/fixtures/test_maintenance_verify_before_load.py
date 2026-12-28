"""Exercise the real maintenance CLI before a local-only stub write.

Only the temporary expected-directory copy is changed. Generation, verification,
and the stub loader are the original entry points; no URL or database is used.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fixtures.maintenance import generate as gen


@pytest.fixture
def expected_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    original = Path(gen.EXPECTED_DIR) / "s10k.sha256"
    frozen = original.read_bytes()
    directory = tmp_path / "expected"
    directory.mkdir()
    (directory / "s10k.sha256").write_bytes(frozen)
    monkeypatch.setattr(gen, "EXPECTED_DIR", str(directory))
    yield directory
    assert original.read_bytes() == frozen


def _drift_one_expected_digest(expected_dir: Path) -> str:
    target = expected_dir / "s10k.sha256"
    lines = target.read_text(encoding="utf-8").splitlines()
    digest, relative = lines[0].split()
    replacement = ("1" if digest[0] != "1" else "2") + digest[1:]
    lines[0] = f"{replacement}  {relative}"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return f"不一致 {relative}"


def _assert_generated(out: Path) -> None:
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["profile"] == "s10k"
    assert manifest["seed"] == gen.DEFAULT_SEED
    assert manifest["tenant"] == "T1"
    assert manifest["tables"]
    assert all((out / table["file"]).is_file() for table in manifest["tables"].values())


def _assert_local_stub(out: Path) -> None:
    block = json.loads((out / "stub" / "extend-t1.json").read_text(encoding="utf-8"))
    assert len(block["extend"]) == 1
    records = block["extend"][0]["records"]
    assert set(records) == {"equipment", "work_order", "spare_part", "supplier"}
    assert all(isinstance(values, list) and values for values in records.values())


def test_verify_drift_returns_before_local_stub_write(
    tmp_path: Path, expected_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mismatch = _drift_one_expected_digest(expected_dir)
    out = tmp_path / "drift"
    status = gen.main(["--profile", "s10k", "--out", str(out), "--verify", "--load", "stub"])
    captured = capsys.readouterr()

    assert status == 1
    assert f"校验失败:{mismatch}" in captured.err
    assert "校验和与 expected 不一致" in captured.out
    _assert_generated(out)
    assert gen.verify("s10k", str(out)) == [mismatch]
    assert not (out / "stub" / "extend-t1.json").exists()
    assert not (out / "stub").exists()


def test_verified_generation_still_writes_local_stub(
    tmp_path: Path, expected_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (expected_dir / "s10k.sha256").is_file()
    out = tmp_path / "verified"
    status = gen.main(["--profile", "s10k", "--out", str(out), "--verify", "--load", "stub"])
    captured = capsys.readouterr()

    assert status == 0
    assert captured.err == ""
    assert "校验和与 expected 一致" in captured.out
    _assert_generated(out)
    assert gen.verify("s10k", str(out)) == []
    _assert_local_stub(out)


def test_unverified_generation_still_writes_local_stub(
    tmp_path: Path, expected_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mismatch = _drift_one_expected_digest(expected_dir)
    out = tmp_path / "unverified"
    status = gen.main(["--profile", "s10k", "--out", str(out), "--load", "stub"])
    captured = capsys.readouterr()

    assert status == 0
    assert captured.err == ""
    assert "校验和与 expected" not in captured.out
    _assert_generated(out)
    assert gen.verify("s10k", str(out)) == [mismatch]
    _assert_local_stub(out)


def test_default_generation_still_only_generates(
    tmp_path: Path, expected_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (expected_dir / "s10k.sha256").is_file()
    out = tmp_path / "default"
    status = gen.main(["--profile", "s10k", "--out", str(out)])
    captured = capsys.readouterr()

    assert status == 0
    assert captured.err == ""
    assert "校验和与 expected" not in captured.out
    _assert_generated(out)
    assert gen.verify("s10k", str(out)) == []
    assert not (out / "stub").exists()
