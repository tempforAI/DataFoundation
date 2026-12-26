"""Cgroup v1/v2 complete hierarchy: synthetic filesystem, no host modification."""

from pathlib import Path

import pytest

from datafoundation.engine.resources import measured_memory_limit_bytes

MIB = 1024 * 1024


def _fixture(
    tmp_path: Path, version: str, *, root: str = "/", process: str = "/parent/child"
) -> tuple[Path, Path]:
    mount = tmp_path / "actual mount"
    mount.mkdir()
    proc = tmp_path / "proc"
    proc.mkdir()
    controllers = "0::" if version == "cgroup2" else "5:memory:"
    (proc / "cgroup").write_text(controllers + process + "\n")
    target = str(mount).replace(" ", r"\040")
    options = "rw" if version == "cgroup2" else "rw,memory"
    (proc / "mountinfo").write_text(f"41 40 0:37 {root} {target} rw - {version} none {options}\n")
    return proc, mount


@pytest.mark.parametrize("version", ["cgroup", "cgroup2"])
def test_actual_child_and_ancestor_minimum(tmp_path: Path, version: str) -> None:
    proc, mount = _fixture(tmp_path, version)
    parent = mount / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    file = "memory.max" if version == "cgroup2" else "memory.limit_in_bytes"
    (mount / file).write_text(str(4096 * MIB))
    (parent / file).write_text(str(1024 * MIB))
    (child / file).write_text(str(2048 * MIB))
    assert measured_memory_limit_bytes(proc) == 1024 * MIB
    (child / file).write_text(str(512 * MIB))
    assert measured_memory_limit_bytes(proc) == 512 * MIB
    (child / file).write_text("max" if version == "cgroup2" else str(2**62))
    assert measured_memory_limit_bytes(proc) == 1024 * MIB
    (parent / file).unlink()
    assert measured_memory_limit_bytes(proc) is None


def test_v2_root_unlimited_and_partial_mount_rejected(tmp_path: Path) -> None:
    proc, mount = _fixture(tmp_path, "cgroup2", process="/child")
    child = mount / "child"
    child.mkdir()
    (child / "memory.max").write_text(str(MIB * 768))
    assert measured_memory_limit_bytes(proc) == 768 * MIB
    (child / "memory.max").write_text("max")
    assert measured_memory_limit_bytes(proc) is None
    (proc / "mountinfo").write_text(
        f"41 40 0:37 /child {str(mount).replace(' ', r'\040')} rw - cgroup2 none rw\n"
    )
    (mount / "memory.max").write_text(str(MIB * 768))
    assert measured_memory_limit_bytes(proc) is None


def test_ambiguous_malformed_and_symlink_limits_fail_closed(tmp_path: Path) -> None:
    proc, mount = _fixture(tmp_path, "cgroup2", process="/")
    limit = mount / "memory.max"
    for bad in ("", "-1", "0", "0x1000"):
        limit.write_text(bad)
        assert measured_memory_limit_bytes(proc) is None
    limit.unlink()
    external = tmp_path / "not-a-limit"
    external.write_text(str(MIB * 768))
    limit.symlink_to(external)
    assert measured_memory_limit_bytes(proc) is None
    (proc / "cgroup").write_text("0::/../outside\n")
    assert measured_memory_limit_bytes(proc) is None


def test_hybrid_uses_actual_v1_memory_controller(tmp_path: Path) -> None:
    proc, mount = _fixture(tmp_path, "cgroup", process="/")
    (proc / "cgroup").write_text("0::/elsewhere\n5:memory:/\n")
    (mount / "memory.limit_in_bytes").write_text(str(2048 * MIB))
    assert measured_memory_limit_bytes(proc) == 2048 * MIB
    # Ambiguous memory hierarchy/mount is not a trustworthy limit.
    (proc / "cgroup").write_text("5:memory:/\n6:memory:/another\n")
    assert measured_memory_limit_bytes(proc) is None
