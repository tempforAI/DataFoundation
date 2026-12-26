from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from datafoundation.config import Role, Settings, load_settings
from datafoundation.store import backup_retention
from datafoundation.store.backup_codec import (
    FILES,
    BackupError,
    EncryptWriter,
    manifest_sig,
    master_id,
)
from tests.support.env import base_env, random_key


def generation(root: Path, cfg: Settings, name: str, at: str, purpose: str | None) -> Path:
    path = root / ("df-" + name)
    path.mkdir(mode=0o700)
    key = cfg.backup_key
    assert key is not None
    files = {}
    for filename in FILES:
        with (path / filename).open("wb") as stream:
            writer = EncryptWriter(stream, filename, key)
            writer.write(b"synthetic backup")
            files[filename] = asdict(writer.finish())
    data = {
        "format": "df/backup/v1",
        "snapshot_at": at + "T02:00:00+00:00",
        "master_id": master_id(cfg.master_key),
        "migrations": [],
        "tier": 1,
        "storage": "local",
        "files": files,
    }
    if purpose:
        data["purpose"] = purpose
    raw = json.dumps(data).encode()
    (path / "manifest.json").write_bytes(raw)
    (path / "manifest.sig").write_text(manifest_sig(key, raw))
    return path


@pytest.mark.security
@pytest.mark.req("14:14-24")
def test_retention_authenticated_dry_run_and_protection(tmp_path: Path) -> None:
    cfg = load_settings(base_env(DF_BACKUP_KEY=random_key()), Role.TOOLS)
    older = generation(tmp_path, cfg, "old", "2026-10-02", "daily")
    week = generation(tmp_path, cfg, "week", "2026-12-06", "daily")
    month = generation(tmp_path, cfg, "month", "2026-12-01", "daily")
    latest = generation(tmp_path, cfg, "latest", "2026-12-24", "daily")
    protected = [
        generation(tmp_path, cfg, name, "2026-01-02", purpose)
        for name, purpose in (
            ("manual", "manual"),
            ("upgrade", "pre-upgrade"),
            ("migration", "pre-migration"),
            ("legacy", None),
        )
    ]
    assert backup_retention.prune(
        tmp_path, cfg, daily=1, weekly=1, monthly=1, timezone="UTC", confirmed=False
    ) == [older.name]
    assert older.is_dir()
    bad = protected[0] / "manifest.sig"
    original = bad.read_bytes()
    bad.write_bytes(b"bad")
    with pytest.raises(BackupError):
        backup_retention.prune(
            tmp_path, cfg, daily=1, weekly=1, monthly=1, timezone="UTC", confirmed=True
        )
    assert older.is_dir()
    bad.write_bytes(original)
    assert backup_retention.prune(
        tmp_path, cfg, daily=1, weekly=1, monthly=1, timezone="UTC", confirmed=True
    ) == [older.name]
    assert not older.exists()
    assert all(p.is_dir() for p in [week, month, latest, *protected])


@pytest.mark.security
@pytest.mark.req("14:14-24")
def test_retention_rejects_non_directory_and_invalid_zone(tmp_path: Path) -> None:
    cfg = load_settings(base_env(DF_BACKUP_KEY=random_key()), Role.TOOLS)
    (tmp_path / "df-fake").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(BackupError):
        backup_retention.plan(tmp_path, cfg, daily=1, weekly=0, monthly=0)
    with pytest.raises(BackupError):
        backup_retention.plan(tmp_path, cfg, daily=1, weekly=0, monthly=0, timezone="invalid/zone")
