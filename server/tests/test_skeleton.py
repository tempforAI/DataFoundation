"""骨架完整性(18 P1-02 产出、02 §5):16 个包都在且可导入,每个包的说明写了职责与分册出处。"""

from __future__ import annotations

import importlib
import pkgutil

import pytest

import datafoundation

PACKAGES = (
    "bridge",
    "tenancy",
    "policy",
    "gateway",
    "connect",
    "engine",
    "pipeline",
    "semantic",
    "ai",
    "actions",
    "dashboards",
    "openapi",
    "jobs",
    "store",
    "audit",
    "api",
)


def test_exactly_the_sixteen_packages_exist() -> None:
    found = {m.name for m in pkgutil.iter_modules(datafoundation.__path__) if m.ispkg}
    assert found == set(PACKAGES)


@pytest.mark.parametrize("name", PACKAGES)
def test_package_imports_and_documents_its_duty(name: str) -> None:
    module = importlib.import_module(f"datafoundation.{name}")
    assert module.__doc__ and "§" in module.__doc__, f"{name} 的说明要写职责与分册出处"
