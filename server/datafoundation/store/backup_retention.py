"""Authenticated local backup retention; never prune protected generations."""

from __future__ import annotations

import shutil
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from datafoundation.config import Settings
from datafoundation.store import backup
from datafoundation.store.backup_codec import BackupError


def plan(
    root: Path, settings: Settings, *, daily: int, weekly: int, monthly: int, timezone: str = "UTC"
) -> list[Path]:
    if daily < 1 or weekly < 0 or monthly < 0:
        raise BackupError("invalid_backup_retention")
    if not root.is_dir() or root.is_symlink():
        raise BackupError("backup_root_invalid")
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise BackupError("invalid_backup_timezone") from None
    entries = []
    for folder in sorted(root.glob("df-*")):
        if not folder.is_dir() or folder.is_symlink():
            raise BackupError("backup_directory_invalid")
        # Any corrupt/unverified generation blocks pruning; don't delete the
        # previous known-good copy based on an untrusted or damaged manifest.
        metadata = backup.verify(folder, settings)
        try:
            at = datetime.fromisoformat(metadata["snapshot_at"])
            if at.utcoffset() is None:
                raise ValueError
            at = at.astimezone(zone)
        except (KeyError, TypeError, ValueError):
            raise BackupError("backup_manifest_invalid") from None
        entries.append((at, folder, metadata.get("purpose", "manual")))
    entries.sort(reverse=True)
    keep = {folder for _, folder, purpose in entries if purpose != "daily"}
    seen_days: set[date] = set()
    seen_weeks: set[tuple[int, int]] = set()
    seen_months: set[tuple[int, int]] = set()
    for at, folder, purpose in entries:
        if purpose != "daily":
            continue
        day = at.date()
        week = at.isocalendar()[:2]
        month = (at.year, at.month)
        if len(seen_days) < daily and day not in seen_days:
            seen_days.add(day)
            keep.add(folder)
        if at.weekday() == 6 and len(seen_weeks) < weekly and week not in seen_weeks:
            seen_weeks.add(week)
            keep.add(folder)
        if at.day == 1 and len(seen_months) < monthly and month not in seen_months:
            seen_months.add(month)
            keep.add(folder)
    if entries:
        keep.add(entries[0][1])
    return [folder for _, folder, purpose in entries if purpose == "daily" and folder not in keep]


def prune(
    root: Path,
    settings: Settings,
    *,
    daily: int,
    weekly: int,
    monthly: int,
    timezone: str,
    confirmed: bool,
) -> list[str]:
    candidates = plan(
        root, settings, daily=daily, weekly=weekly, monthly=monthly, timezone=timezone
    )
    names = [p.name for p in candidates]
    if not confirmed:
        return names
    # Verify a second time immediately before deleting only these private daily
    # directories; authenticated protected-purpose backups are never selected.
    for path in candidates:
        if path.parent != root or path.is_symlink():
            raise BackupError("backup_directory_invalid")
        if backup.verify(path, settings).get("purpose") != "daily":
            raise BackupError("backup_protected_generation")
        quarantine = root / (".prune-" + path.name)
        if quarantine.exists():
            raise BackupError("backup_prune_collision")
        path.rename(quarantine)
        shutil.rmtree(quarantine)
    return names
