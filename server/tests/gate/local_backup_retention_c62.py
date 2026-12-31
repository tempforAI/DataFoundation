"""Default local retention through the original operator command, not restore or remote backup.

All generations and configuration in this test are newly created synthetic material.
Only the owned root constant and previously absent test environment keys are bound.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from datetime import date
from io import StringIO
from pathlib import Path
from typing import Literal

import pytest

type _Identity = tuple[int, int, int]
type _DirectoryState = tuple[int, int, int, int]
type _FileState = tuple[int, int, int, int, int, int, str]
type _GenerationState = tuple[_DirectoryState, tuple[_FileState, ...]]
type _CommandStage = Literal["first", "yes", "last"]

# The expected calendar union is explicit and independent of the production plan.
_DAILY_KEPT = (
    "2026-06-22",
    "2026-06-23",
    "2026-06-24",
    "2026-06-25",
    "2026-06-26",
    "2026-06-27",
    "2026-06-28",
    "2026-06-07",
    "2026-06-14",
    "2026-06-21",
    "2026-01-01",
    "2026-02-01",
    "2026-03-01",
    "2026-04-01",
    "2026-05-01",
    "2026-06-01",
)
_DAILY_REMOVED = ("2026-06-20", "2026-05-31", "2025-12-01")
_PROTECTED = (
    ("2025-11-25", "manual"),
    ("2025-11-26", "pre-upgrade"),
    ("2025-11-27", "pre-migration"),
)
_FILES = ("meta.dump.enc", "lake.tar.enc", "files.tar.enc", "manifest.json", "manifest.sig")


@dataclass
class _Run:
    stage: str = "imports"
    counts: dict[str, int] = field(default_factory=dict)


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise AssertionError(code)


def _name(day: str) -> str:
    parsed = date.fromisoformat(day)
    _require(parsed.isoformat() == day, "synthetic_date_invalid")
    return "df-" + parsed.strftime("%Y%m%d-020000-000000")


def _root_guard(root: Path, parent: Path, identity: _Identity) -> None:
    info = root.lstat()
    _require(root.parent == parent and root.is_absolute(), "owned_root_parent_changed")
    _require(not stat.S_ISLNK(info.st_mode), "owned_root_is_link")
    _require(stat.S_ISDIR(info.st_mode), "owned_root_not_directory")
    _require(root.resolve(strict=True) == root, "owned_root_resolution_changed")
    _require((info.st_dev, info.st_ino, info.st_uid) == identity, "owned_root_identity_changed")
    _require(info.st_uid == os.geteuid(), "owned_root_owner_changed")
    _require(stat.S_IMODE(info.st_mode) == 0o700, "owned_root_mode_changed")


def _folder_guard(folder: Path, root: Path) -> _DirectoryState:
    info = folder.lstat()
    _require(folder.parent == root and not stat.S_ISLNK(info.st_mode), "generation_not_owned")
    _require(stat.S_ISDIR(info.st_mode), "generation_not_directory")
    _require(folder.resolve(strict=True).parent == root, "generation_resolution_changed")
    _require(info.st_uid == os.geteuid(), "generation_owner_changed")
    _require(stat.S_IMODE(info.st_mode) == 0o700, "generation_mode_changed")
    return info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode)


def _file_guard(path: Path, folder: Path) -> _FileState:
    info = path.lstat()
    _require(path.parent == folder and not stat.S_ISLNK(info.st_mode), "payload_not_owned")
    _require(stat.S_ISREG(info.st_mode), "payload_not_regular")
    _require(info.st_uid == os.geteuid() and info.st_nlink == 1, "payload_owner_or_link_changed")
    _require(stat.S_IMODE(info.st_mode) == 0o600, "payload_mode_changed")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return (
        info.st_dev,
        info.st_ino,
        info.st_uid,
        stat.S_IMODE(info.st_mode),
        info.st_nlink,
        info.st_size,
        digest,
    )


def _snapshot(
    root: Path, parent: Path, identity: _Identity, names: frozenset[str]
) -> dict[str, _GenerationState]:
    _root_guard(root, parent, identity)
    _require({entry.name for entry in root.iterdir()} == names, "generation_set_changed")
    result: dict[str, _GenerationState] = {}
    for name in sorted(names):
        folder = root / name
        directory = _folder_guard(folder, root)
        _require({entry.name for entry in folder.iterdir()} == set(_FILES), "payload_set_changed")
        result[name] = directory, tuple(_file_guard(folder / name, folder) for name in _FILES)
    return result


def _cleanup(root: Path, parent: Path, identity: _Identity, known: frozenset[str]) -> None:
    _root_guard(root, parent, identity)
    allowed = known | frozenset(".prune-" + _name(day) for day in _DAILY_REMOVED)
    for folder in root.iterdir():
        _require(folder.name in allowed, "cleanup_generation_unknown")
        _folder_guard(folder, root)
        for path in folder.iterdir():
            _require(path.name in _FILES, "cleanup_payload_unknown")
            _file_guard(path, folder)
    shutil.rmtree(root)
    _require(not root.exists() and not root.is_symlink(), "owned_root_cleanup_failed")


def _diagnostic(exc: Exception, stage: str) -> None:
    if isinstance(exc, AssertionError):
        category = "assertion"
    elif isinstance(exc, ImportError):
        category = "import"
    elif isinstance(exc, TypeError):
        category = "type"
    elif isinstance(exc, ValueError):
        category = "value"
    elif isinstance(exc, KeyError):
        category = "key"
    elif isinstance(exc, OSError):
        category = "os"
    else:
        category = "other"
    lines: list[int] = []
    trace = exc.__traceback__
    while trace is not None:
        if trace.tb_frame.f_code.co_filename == __file__ and trace.tb_lineno not in lines:
            lines.append(trace.tb_lineno)
        trace = trace.tb_next
    # No exception message, locals, paths, command output, keys or backup contents.
    print(
        "C62_DIAG "
        + json.dumps({"stage": stage, "category": category, "lines": lines[:16]}, sort_keys=True)
    )


def _exercise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config, run: _Run
) -> None:
    # Import only the original positive generation helper; none of its old tests is selected.
    from datafoundation import admin
    from datafoundation.config import Role
    from datafoundation.store.backup_codec import FILES
    from tests.support.env import base_env, random_key
    from tests.test_backup_retention import generation

    _require(tuple(FILES) == _FILES[:3], "original_payload_names_changed")
    original_root = admin.BACKUP_ROOT  # Keep the object; never inspect its host path.
    initial_env_names = frozenset(os.environ)
    _require(
        not any(
            key.startswith("ZENS_") or (key.startswith("DF_") and key != "DF_TEST_GATE")
            for key in initial_env_names
        ),
        "deployment_environment_not_isolated",
    )
    run.stage = "environment"
    _require(os.environ.get("DF_TEST_GATE") == "1", "gate_mode_required")
    env = base_env(DF_BACKUP_KEY=random_key())
    _require(set(env).isdisjoint(initial_env_names), "synthetic_environment_keys_not_new")
    base_option = pytestconfig.getoption("basetemp")
    _require(isinstance(base_option, (str, Path)), "owned_basetemp_required")
    if not isinstance(base_option, (str, Path)):
        raise AssertionError("owned_basetemp_required")
    base = Path(base_option)
    checkout = Path(__file__).resolve(strict=True).parents[3]
    scope = base.parent
    tag = scope.name.split("-")
    job_tmp = Path(os.environ["TMPDIR"])
    _require(
        base.is_absolute()
        and base.name == "cases"
        and len(tag) == 5
        and tag[:3] == ["df", "c62", "retention"]
        and all(word.isascii() and word.isdigit() for word in tag[3:])
        and job_tmp == scope / "tmp"
        and not scope.is_relative_to(checkout)
        and not checkout.is_relative_to(scope),
        "basetemp_not_in_current_job",
    )
    for private in (scope, job_tmp):
        info = private.lstat()
        _require(
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o700
            and private.resolve(strict=True) == private,
            "current_job_temp_not_private",
        )
    _require(base.is_absolute() and base.resolve(strict=True) == base, "basetemp_not_absolute")
    base_info = base.lstat()
    _require(
        stat.S_ISDIR(base_info.st_mode)
        and not stat.S_ISLNK(base_info.st_mode)
        and base_info.st_uid == os.geteuid()
        and stat.S_IMODE(base_info.st_mode) == 0o700,
        "basetemp_not_private",
    )
    parent = tmp_path
    parent_info = parent.lstat()
    _require(
        parent.parent == base
        and parent.resolve(strict=True) == parent
        and stat.S_ISDIR(parent_info.st_mode)
        and not stat.S_ISLNK(parent_info.st_mode)
        and parent_info.st_uid == os.geteuid()
        and stat.S_IMODE(parent_info.st_mode) == 0o700,
        "case_directory_not_owned",
    )
    kept_daily = frozenset(_name(day) for day in _DAILY_KEPT)
    removed_order = tuple(_name(day) for day in _DAILY_REMOVED)
    protected = frozenset(_name(day) for day, _ in _PROTECTED)
    retained = kept_daily | protected
    all_names = retained | frozenset(removed_order)
    _require(
        len(kept_daily) == 16 and len(protected) == 3 and len(all_names) == 22,
        "synthetic_calendar_not_distinct",
    )
    root = parent / "c62-owned"
    root.mkdir(mode=0o700)
    root_info = root.lstat()
    identity = root_info.st_dev, root_info.st_ino, root_info.st_uid
    try:
        _root_guard(root, parent, identity)
        with monkeypatch.context() as scoped:
            for key, value in env.items():
                scoped.setenv(key, value)
            scoped.setattr(admin, "BACKUP_ROOT", root)
            cfg = admin.settings(Role.TOOLS)
            _require(cfg.tier == 1 and cfg.lake_storage == "local", "synthetic_scope_changed")
            _require(cfg.backup_key is not None, "synthetic_backup_key_missing")
            _require(cfg.backup_key != cfg.master_key, "synthetic_keys_not_independent")
            run.stage = "fixture"
            for day in (*_DAILY_KEPT, *_DAILY_REMOVED):
                generation(root, cfg, _name(day).removeprefix("df-"), day, "daily")
            for day, purpose in _PROTECTED:
                generation(root, cfg, _name(day).removeprefix("df-"), day, purpose)
            for name in all_names:
                folder = root / name
                _folder_guard(folder, root)
                _require(
                    {entry.name for entry in folder.iterdir()} == set(_FILES),
                    "fixture_payload_set_changed",
                )
                for filename in _FILES:
                    path = folder / filename
                    info = path.lstat()
                    _require(
                        stat.S_ISREG(info.st_mode)
                        and not stat.S_ISLNK(info.st_mode)
                        and info.st_uid == os.geteuid()
                        and info.st_nlink == 1,
                        "fixture_payload_not_owned",
                    )
                    path.chmod(0o600)
            before = _snapshot(root, parent, identity, all_names)
            run.counts.update(
                initial_total=len(before),
                initial_daily=len(set(before) & (kept_daily | frozenset(removed_order))),
                initial_protected=len(set(before) & protected),
                initial_files=sum(len(evidence[1]) for evidence in before.values()),
            )

            def invoke(stage: _CommandStage, confirmed: bool) -> tuple[str, ...]:
                _root_guard(root, parent, identity)
                _require(admin.BACKUP_ROOT is root, "bound_root_changed")
                expected = retained if stage == "last" else all_names
                current = _snapshot(root, parent, identity, expected)
                target = {name: before[name] for name in expected}
                _require(current == target, "precommand_generation_changed")
                argv = ["backup", "prune"]
                if confirmed:
                    argv.append("--yes")
                stdout, stderr = StringIO(), StringIO()
                run.counts["commands"] = run.counts.get("commands", 0) + 1
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    rc = admin.admin_main(argv)
                run.counts[stage + "_rc"] = rc
                run.counts[stage + "_stderr_empty"] = int(stderr.getvalue() == "")
                _require(rc == 0, "original_prune_command_failed")
                _require(stderr.getvalue() == "", "original_prune_stderr_not_empty")
                try:
                    payload: object = json.loads(stdout.getvalue())
                except (TypeError, ValueError):
                    raise AssertionError("original_prune_output_invalid") from None
                _require(isinstance(payload, dict), "original_prune_output_not_object")
                if not isinstance(payload, dict):
                    raise AssertionError("original_prune_output_not_object")
                _require(
                    set(payload) == {"dry_run", "generations"},
                    "original_prune_output_keys_changed",
                )
                _require(payload["dry_run"] is (not confirmed), "original_prune_mode_changed")
                values = payload["generations"]
                _require(isinstance(values, list), "original_prune_names_not_list")
                if not isinstance(values, list):
                    raise AssertionError("original_prune_names_not_list")
                names: list[str] = []
                for value in values:
                    if not isinstance(value, str) or value not in all_names:
                        raise AssertionError("original_prune_name_not_owned")
                    names.append(value)
                _require(len(set(names)) == len(names), "original_prune_duplicate_name")
                run.counts[stage + "_selected"] = len(names)
                return tuple(names)

            run.stage = "preview"
            preview = invoke("first", False)
            _require(preview == removed_order, "default_preview_not_expected_calendar")
            after_preview = _snapshot(root, parent, identity, all_names)
            run.counts["first_remaining"] = len(after_preview)
            run.counts["first_unchanged"] = int(after_preview == before)
            _require(after_preview == before, "dry_run_changed_generation")

            # Only the exact plan already seen above authorizes deletion of these own fixtures.
            run.stage = "confirmed"
            confirmed = invoke("yes", True)
            _require(confirmed == preview == removed_order, "confirmed_plan_changed")
            after = _snapshot(root, parent, identity, retained)
            run.counts.update(
                final_daily=len(set(after) & kept_daily),
                final_protected=len(set(after) & protected),
                final_total=len(after),
                retained_unchanged=int(after == {name: before[name] for name in retained}),
            )
            _require(
                after == {name: before[name] for name in retained},
                "retained_generation_changed",
            )
            run.stage = "remaining"
            last = invoke("last", False)
            _require(last == (), "second_preview_not_empty")
            last_snapshot = _snapshot(root, parent, identity, retained)
            run.counts["last_remaining"] = len(last_snapshot)
            run.counts["last_unchanged"] = int(last_snapshot == after)
            _require(last_snapshot == after, "second_dry_run_changed_generation")
            residue = sum(entry.name.startswith(".prune-") for entry in root.iterdir())
            run.counts["quarantine_remaining"] = residue
            _require(residue == 0, "owned_quarantine_not_empty")
            _require(run.counts["commands"] == 3, "original_command_count_changed")
    finally:
        try:
            _cleanup(root, parent, identity, all_names)
            run.counts["owned_root_removed"] = int(not root.exists() and not root.is_symlink())
            run.counts["env_keys_restored"] = int(frozenset(os.environ) == initial_env_names)
            run.counts["backup_root_restored"] = int(admin.BACKUP_ROOT is original_root)
            _require(run.counts["env_keys_restored"] == 1, "synthetic_environment_not_removed")
            _require(run.counts["backup_root_restored"] == 1, "root_binding_not_restored")
        except Exception:
            run.stage = "cleanup"
            raise


@pytest.mark.req("14:14-27")
def test_operator_default_backup_retention_keeps_calendar_union(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
) -> None:
    run = _Run()
    try:
        _exercise(tmp_path, monkeypatch, pytestconfig, run)
    except Exception as exc:
        _diagnostic(exc, run.stage)
        raise
    finally:
        # Missing fields mean not reached, never zero-filled or counted as a pass.
        print("C62_RETENTION_COUNTS " + json.dumps(run.counts, sort_keys=True))
