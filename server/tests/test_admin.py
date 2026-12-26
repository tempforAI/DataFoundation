"""P1-19 administration bootstrap and fail-close unit checks."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from datafoundation.admin import admin_main, init_dirs, worker_healthy


@pytest.mark.req("14:14-01")
def test_init_dirs_permissions_and_reuse(tmp_path: Path) -> None:
    init_dirs(tmp_path, os.getuid(), os.getgid())
    for rel in ("lake", "files", "incoming", "tmp", "tmp/worker"):
        p = tmp_path / rel
        assert p.is_dir()
        assert p.stat().st_mode & 0o777 == 0o700
    marker = tmp_path / "files" / "keep"
    marker.write_text("keep")
    init_dirs(tmp_path, os.getuid(), os.getgid())
    assert marker.read_text() == "keep"


@pytest.mark.security
@pytest.mark.req("15:S-09")
def test_init_dirs_rejects_symlinks(tmp_path: Path) -> None:
    external = tmp_path / "external"
    external.mkdir(mode=0o755)
    root = tmp_path / "data"
    root.mkdir()
    (root / "lake").symlink_to(external, target_is_directory=True)
    with pytest.raises(OSError):
        init_dirs(root, os.getuid(), os.getgid())
    assert external.stat().st_mode & 0o777 == 0o755


@pytest.mark.req("14:14-30")
def test_worker_liveness_fails_closed(tmp_path: Path) -> None:
    p = tmp_path / "alive"
    assert not worker_healthy(p, now=100)
    p.touch()
    os.utime(p, (100, 100))
    assert worker_healthy(p, now=190)
    assert not worker_healthy(p, now=191)
    assert not worker_healthy(p, now=99)


@pytest.mark.req("14:14-10")
def test_check_config_reports_categories_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DF_MASTER_KEY", "confidential-not-a-key")
    assert admin_main(["check-config", "--role", "tools"]) != 0
    captured = capsys.readouterr()
    assert "DF_MASTER_KEY" in captured.err
    assert "confidential-not-a-key" not in captured.err
