"""版本号单一来源:包内 `__version__` 与 pyproject 一致(/readyz、/me、迁移记录都用它)。"""

from __future__ import annotations

import tomllib
from pathlib import Path

import datafoundation


def test_package_version_matches_pyproject() -> None:
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
    assert datafoundation.__version__ == project["version"]
    assert project["scripts"] == {
        "df-server": "datafoundation.entrypoints:server_main",
        "df-worker": "datafoundation.entrypoints:worker_main",
        "df-admin": "datafoundation.admin:admin_main",
    }
