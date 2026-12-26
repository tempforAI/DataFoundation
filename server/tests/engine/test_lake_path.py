"""Real local directory mode/identity negatives; no mount or native engine."""

import os
from pathlib import Path
from uuid import UUID

import pytest

from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.lake_path import open_verified_lake_paths, recheck_lake_paths
from datafoundation.store.lake_catalog import LakeCatalogIdentity

IDENTITY = LakeCatalogIdentity(UUID(int=1))


def dirs(root: Path) -> tuple[Path, Path]:
    lake, files = (root / area / str(IDENTITY.tenant_id) for area in ("lake", "files"))
    for path in (lake, files):
        path.mkdir(parents=True, mode=0o700)
    return lake, files


def test_actual_worker_private_paths_and_server_rejects_writable_mount(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    lake, files = dirs(root)
    # The fixture uses the executor's ordinary writable filesystem, not an OS
    # readonly bind mount. The real server gate must not pretend it is readonly.
    assert not os.statvfs(lake).f_flag & os.ST_RDONLY
    with open_verified_lake_paths(root, IDENTITY, "worker") as proof:
        assert proof.lake.path == lake and proof.files.path == files
        recheck_lake_paths(root, IDENTITY, proof)
        with pytest.raises(EngineUnavailable):
            with open_verified_lake_paths(root, IDENTITY, "server"):
                pass
        # Replace only this synthetic fixture directory. Names alone are not
        # evidence of the same actual directory identity.
        lake.rename(lake.with_name("old"))
        lake.mkdir(mode=0o700)
        with pytest.raises(EngineUnavailable):
            recheck_lake_paths(root, IDENTITY, proof)


def test_symlink_or_insecure_tenant_mode_is_refused(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    lake, files = dirs(root)
    files.chmod(0o755)
    with pytest.raises(EngineUnavailable):
        with open_verified_lake_paths(root, IDENTITY, "worker"):
            pass
    files.chmod(0o700)
    files.rename(files.with_name("real"))
    files.symlink_to(files.with_name("real"), target_is_directory=True)
    with pytest.raises(EngineUnavailable):
        with open_verified_lake_paths(root, IDENTITY, "worker"):
            pass
    assert lake.is_dir()
