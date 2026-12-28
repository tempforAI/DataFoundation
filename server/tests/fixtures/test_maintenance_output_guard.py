"""Preserve accidentally selected maintenance output directories through the real CLI.

Every path and file in these tests is created under pytest-owned temporary
directories. Frozen expectations are copied before any --write-expected call;
no database, URL, user directory, or external loader is involved.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fixtures.maintenance import generate as gen

PROFILES = ("eval", "s10k", "s1m", "s10m")
ORIGINAL_EXPECTED = Path(gen.EXPECTED_DIR)


@pytest.fixture(autouse=True)
def frozen_expected_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    original = {
        f"{profile}.sha256": (ORIGINAL_EXPECTED / f"{profile}.sha256").read_bytes()
        for profile in PROFILES
    }
    directory = tmp_path / "expected"
    directory.mkdir()
    for name, content in original.items():
        (directory / name).write_bytes(content)
    monkeypatch.setattr(gen, "EXPECTED_DIR", str(directory))
    yield directory
    assert {name: (directory / name).read_bytes() for name in original} == original
    assert {name: (ORIGINAL_EXPECTED / name).read_bytes() for name in original} == original


@pytest.fixture(scope="module")
def standard_outputs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("standard-maintenance")
    outputs = {}
    for profile in ("s10k", "s1m"):
        directory = root / profile
        gen.generate(profile, gen.DEFAULT_SEED, str(directory))
        assert gen.verify(profile, str(directory)) == []
        outputs[profile] = directory
    return outputs


def _copy_output(standard_outputs: dict[str, Path], profile: str, target: Path) -> Path:
    shutil.copytree(standard_outputs[profile], target)
    return target


def _snapshot(directory: Path) -> tuple[tuple[str, str, int, int, int, str], ...]:
    entries = []
    for path in [directory, *sorted(directory.rglob("*"))]:
        relative = "." if path == directory else path.relative_to(directory).as_posix()
        stat = path.stat()
        if path.is_dir():
            kind, digest = "directory", ""
        else:
            assert path.is_file()
            kind, digest = "file", gen.sha256(str(path))
        entries.append((relative, kind, stat.st_mode, stat.st_size, stat.st_mtime_ns, digest))
    return tuple(entries)


def _frozen_files(profile: str) -> dict[str, str]:
    text = (Path(gen.EXPECTED_DIR) / f"{profile}.sha256").read_text(encoding="utf-8")
    return {relative: digest for digest, relative in (line.split() for line in text.splitlines())}


def _assert_frozen_output(profile: str, directory: Path) -> None:
    files = {
        path.relative_to(directory).as_posix(): gen.sha256(str(path))
        for path in directory.rglob("*")
        if path.is_file()
    }
    assert files == _frozen_files(profile)
    assert gen.verify(profile, str(directory)) == []


def _assert_refused_without_writes(
    directory: Path, capsys: pytest.CaptureFixture[str], *options: str
) -> None:
    before = _snapshot(directory)
    status = gen.main(["--profile", "s10k", "--out", str(directory), *options])
    captured = capsys.readouterr()
    assert _snapshot(directory) == before
    assert status == 1
    assert "请使用新空目录" in captured.err
    assert "生成 s10k:" not in captured.out


@pytest.mark.parametrize("already_exists", [False, True], ids=["new", "empty"])
def test_new_and_empty_output_preserve_original_frozen_content(
    tmp_path: Path, already_exists: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "output"
    if already_exists:
        output.mkdir()
    assert gen.main(["--profile", "s10k", "--out", str(output), "--verify"]) == 0
    assert capsys.readouterr().err == ""
    _assert_frozen_output("s10k", output)


@pytest.mark.parametrize(
    ("source_profile", "target_profile"),
    [("s10k", "s10k"), ("s1m", "s10k"), ("s10k", "s1m")],
    ids=["same-tier", "large-to-small", "small-to-large"],
)
def test_frozen_directory_can_be_reused_without_extra_output(
    tmp_path: Path,
    standard_outputs: dict[str, Path],
    source_profile: str,
    target_profile: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = _copy_output(standard_outputs, source_profile, tmp_path / "output")
    assert gen.main(["--profile", target_profile, "--out", str(output), "--verify"]) == 0
    assert capsys.readouterr().err == ""
    _assert_frozen_output(target_profile, output)
    assert not (output / "stub").exists()


def test_empty_stub_directory_stays_empty_on_verified_reuse(
    tmp_path: Path,
    standard_outputs: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = _copy_output(standard_outputs, "s10k", tmp_path / "output")
    (output / "stub").mkdir()
    assert gen.main(["--profile", "s10k", "--out", str(output), "--verify"]) == 0
    assert capsys.readouterr().err == ""
    _assert_frozen_output("s10k", output)
    assert list((output / "stub").iterdir()) == []


@pytest.mark.parametrize(
    ("seed", "tenant"),
    [(gen.DEFAULT_SEED + 1, "T1"), (gen.DEFAULT_SEED + 1, "T2")],
    ids=["custom-seed", "tenant-t2"],
)
def test_nonstandard_generation_is_allowed_only_for_fresh_output(
    tmp_path: Path, seed: int, tenant: str, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "output"
    options = ["--seed", str(seed), "--tenant", tenant]
    assert gen.main(["--profile", "s10k", "--out", str(output), *options]) == 0
    assert capsys.readouterr().err == ""
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert (manifest["seed"], manifest["tenant"]) == (seed, tenant)
    assert gen.verify("s10k", str(output)) != []
    _assert_refused_without_writes(output, capsys, *options, "--load", "stub")


def test_verified_old_source_may_generate_a_nonstandard_new_target(
    tmp_path: Path,
    standard_outputs: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = _copy_output(standard_outputs, "s10k", tmp_path / "output")
    seed = gen.DEFAULT_SEED + 1
    status = gen.main(
        [
            "--profile",
            "s10k",
            "--out",
            str(output),
            "--seed",
            str(seed),
            "--tenant",
            "T2",
        ]
    )
    assert status == 0
    assert capsys.readouterr().err == ""
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert (manifest["seed"], manifest["tenant"]) == (seed, "T2")
    assert gen.verify("s10k", str(output)) != []


@pytest.mark.parametrize(
    "relative",
    ["notes.txt", "notes.json", "notes.parquet", "archive/notes.txt"],
    ids=["text", "json", "parquet", "nested-text"],
)
def test_mixed_directory_keeps_every_file_and_refuses_before_loading(
    tmp_path: Path,
    standard_outputs: dict[str, Path],
    relative: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = _copy_output(standard_outputs, "s10k", tmp_path / "output")
    notes = output / relative
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_bytes(b"fictional test notes: keep unchanged\n")
    _assert_refused_without_writes(output, capsys, "--verify", "--load", "stub")


@pytest.mark.parametrize(
    "relative", ["manifest.json", "dwd/equipment.parquet"], ids=["manifest", "parquet"]
)
def test_changed_known_file_is_preserved_instead_of_regenerated(
    tmp_path: Path,
    standard_outputs: dict[str, Path],
    relative: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = _copy_output(standard_outputs, "s10k", tmp_path / "output")
    target = output / relative
    target.write_bytes(target.read_bytes() + b"\nfictional temporary edit\n")
    _assert_refused_without_writes(output, capsys, "--verify", "--load", "stub")


def test_missing_known_file_does_not_allow_partial_directory_reuse(
    tmp_path: Path,
    standard_outputs: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = _copy_output(standard_outputs, "s10k", tmp_path / "output")
    (output / "raw" / "erp_equipment.parquet").unlink()
    _assert_refused_without_writes(output, capsys, "--verify", "--load", "stub")


@pytest.mark.parametrize(
    "stub_kind", ["unrelated", "same-name", "generated"], ids=["notes", "same-name", "real-stub"]
)
def test_any_nonempty_stub_is_preserved_and_refused(
    tmp_path: Path,
    standard_outputs: dict[str, Path],
    stub_kind: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = _copy_output(standard_outputs, "s10k", tmp_path / "output")
    if stub_kind == "generated":
        status = gen.main(
            ["--profile", "s10k", "--out", str(output), "--verify", "--load", "stub"]
        )
        assert status == 0
        assert (output / "stub" / "extend-t1.json").is_file()
        assert capsys.readouterr().err == ""
    else:
        stub = output / "stub"
        stub.mkdir()
        name = "extend-t1.json" if stub_kind == "same-name" else "notes.txt"
        (stub / name).write_bytes(b"fictional local stub notes\n")
    _assert_refused_without_writes(output, capsys, "--verify", "--load", "stub")


def test_unknown_directory_is_refused_before_expected_write_or_load(
    tmp_path: Path,
    frozen_expected_copy: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "output"
    output.mkdir()
    (output / "notes.json").write_bytes(b'{"fictional": "keep"}\n')
    expected_before = _snapshot(frozen_expected_copy)
    _assert_refused_without_writes(
        output, capsys, "--write-expected", "--verify", "--load", "stub"
    )
    assert _snapshot(frozen_expected_copy) == expected_before


@pytest.mark.parametrize("kind", ["file-parent", "parent-segment"])
def test_unsuitable_parent_path_returns_a_clear_error_before_writing(
    tmp_path: Path, kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "path-examples"
    base.mkdir()
    note = base / "ordinary-note.txt"
    note.write_text("job-owned example\n", encoding="utf-8")
    target = note / "output" if kind == "file-parent" else base / "child" / ".." / "output"
    before = _snapshot(base)
    status = gen.main(["--profile", "s10k", "--out", str(target)])
    captured = capsys.readouterr()

    assert status == 1
    assert "请使用新空目录" in captured.err
    assert "生成 s10k:" not in captured.out
    assert _snapshot(base) == before
