"""启动校验第 10、11 条(14 §3.6):数据子目录与只读挂载、扩展目录与锁文件。"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from datafoundation.config import Role
from datafoundation.startup import (
    EXTENSION_LOCK_NAME,
    check_data_dirs,
    check_extensions,
    extension_platform,
)

NOBODY = 65534
SERVER_ROOT = Path(__file__).resolve().parents[2]


def make_dirs(root: Path, uid: int | None = None) -> Path:
    for name in ("lake", "files", "incoming", "tmp/worker"):
        (root / name).mkdir(parents=True)
        if uid is not None:
            os.chown(root / name, uid, uid)
    return root


@pytest.mark.req("14:14-08")
def test_missing_subdir_is_data_dir_invalid(tmp_path: Path) -> None:
    make_dirs(tmp_path)
    (tmp_path / "lake").rmdir()
    assert check_data_dirs(tmp_path, Role.SERVER) == "data_dir_invalid"


@pytest.mark.req("14:14-08")
def test_writable_lake_for_server_is_lake_not_readonly(tmp_path: Path) -> None:
    make_dirs(tmp_path)
    assert check_data_dirs(tmp_path, Role.SERVER) == "lake_not_readonly"


def test_worker_needs_every_subdir_writable(tmp_path: Path) -> None:
    make_dirs(tmp_path)
    assert check_data_dirs(tmp_path, Role.WORKER) is None
    (tmp_path / "tmp" / "worker").rmdir()
    assert check_data_dirs(tmp_path, Role.WORKER) == "data_dir_invalid"


def test_wrong_owner_is_data_dir_invalid(tmp_path: Path) -> None:
    make_dirs(tmp_path)
    assert check_data_dirs(tmp_path, Role.WORKER, uid=os.geteuid() + 1) == "data_dir_invalid"


def test_symlinked_subdir_is_rejected(tmp_path: Path) -> None:
    make_dirs(tmp_path / "real")
    make_dirs(tmp_path / "data")
    (tmp_path / "data" / "lake").rmdir()
    (tmp_path / "data" / "lake").symlink_to(tmp_path / "real" / "lake")
    assert check_data_dirs(tmp_path / "data", Role.WORKER) == "data_dir_invalid"


def test_server_layout_passes_for_its_owner_with_read_only_lake() -> None:
    """放行用例:df-server 以属主身份运行,lake/ files/ 不可写、incoming/ 可写。

    权限 0500 代替只读挂载;root 不受权限位约束,所以以 root 跑测试时在子进程里降到 nobody 再判。
    """
    base = Path(tempfile.mkdtemp())
    try:
        base.chmod(0o755)
        uid = NOBODY if os.geteuid() == 0 else None
        root = make_dirs(base / "data", uid)
        (base / "data").chmod(0o755)
        for name in ("lake", "files"):
            (root / name).chmod(0o500)
        if uid is None:
            assert check_data_dirs(root, Role.SERVER) is None
            return
        code = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from datafoundation.config import Role\n"
            "from datafoundation.startup import check_data_dirs\n"
            f"os.setgid({NOBODY}); os.setuid({NOBODY})\n"
            "print(check_data_dirs(Path(sys.argv[1]), Role.SERVER))\n"
        )
        done = subprocess.run(  # noqa: S603 — 固定解释器与固定代码
            [sys.executable, "-c", code, str(root)],
            cwd=SERVER_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert (done.returncode, done.stdout.strip()) == (0, "None"), done.stderr
    finally:
        for name in ("lake", "files"):
            target = base / "data" / name
            if target.exists():
                target.chmod(0o700)
        shutil.rmtree(base)


def make_extensions(ext_dir: Path, version: str = "2.0.1", plat: str = "linux_amd64") -> Path:
    found = ext_dir / f"v{version}" / plat
    found.mkdir(parents=True)
    lines = ["# ducklake-format: 1.1"]
    for name in ("ducklake", "postgres_scanner", "mysql_scanner"):
        body = f"fake {name}".encode()
        (found / f"{name}.duckdb_extension").write_bytes(body)
        lines.append(f"{name} abc1234 {hashlib.sha256(body).hexdigest()} MIT")
    (ext_dir / EXTENSION_LOCK_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return found


def test_extensions_matching_lock_pass(tmp_path: Path) -> None:
    make_extensions(tmp_path)
    assert check_extensions(tmp_path, version="2.0.1", plat="linux_amd64") is None


@pytest.mark.req("14:14-08")
@pytest.mark.parametrize("damage", ["tamper", "extra", "missing", "no_lock", "wrong_version"])
def test_extension_mismatch_is_detected(tmp_path: Path, damage: str) -> None:
    found = make_extensions(tmp_path)
    version = "2.0.1"
    if damage == "tamper":
        (found / "ducklake.duckdb_extension").write_bytes(b"patched")
    elif damage == "extra":
        (found / "httpfs.duckdb_extension").write_bytes(b"unlisted")
    elif damage == "missing":
        (found / "mysql_scanner.duckdb_extension").unlink()
    elif damage == "no_lock":
        (tmp_path / EXTENSION_LOCK_NAME).unlink()
    else:
        version = "2.0.2"
    assert check_extensions(tmp_path, version=version, plat="linux_amd64") == "extensions_mismatch"


def test_platform_name_uses_duckdb_spelling() -> None:
    assert extension_platform() in ("linux_amd64", "linux_arm64")
