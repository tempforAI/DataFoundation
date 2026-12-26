"""Native immutable file view and publisher unit contracts, without a metadata network."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.connect.files.snapshot import Selection, land_confirmed
from datafoundation.engine.async_query import AsyncSnapshotEngine, QueryContext
from datafoundation.engine.cache import CacheLimits, InstanceCache
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from datafoundation.engine.file_views import (
    FileBinding,
    check_bindings,
    inspect_file,
    relative_file,
)
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway import assembly
from datafoundation.gateway.assembly import container_memory_mib
from datafoundation.gateway.file_publisher import FileCatalogPublisher
from datafoundation.gateway.registry import TrustedCatalogRegistry
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.policy.decision import ColumnSpec, DatasetSpec, PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Tx

TENANT, SOURCE, VERSION, DATASET = (UUID(int=i) for i in range(1, 5))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
DS = DatasetSpec(
    TENANT,
    DATASET,
    "raw",
    "orders",
    "lake",
    (
        ColumnSpec(UUID(int=11), "id", "id", "INTEGER", "public"),
        ColumnSpec(UUID(int=12), "region", "region", "VARCHAR", "internal"),
    ),
)


@pytest.fixture
def file_snapshot(tmp_path: Path) -> tuple[Path, Path, FileBinding]:
    root = tmp_path.resolve()
    ext = root / "extensions"
    ext.mkdir()
    for path in (
        root / "files" / str(TENANT),
        root / "incoming" / str(TENANT),
        root / "tmp" / "worker" / str(TENANT),
    ):
        path.mkdir(parents=True)
    material = b"id,region\n1,east\n2,west\n"
    (root / "incoming" / str(TENANT) / f"{VERSION}.upload").write_bytes(material)
    spec = SnapshotSpec(root, ext, TENANT, role="worker", job_id=uuid4())
    landed = land_confirmed(
        spec,
        SOURCE,
        VERSION,
        size=len(material),
        sha256=hashlib.sha256(material).hexdigest(),
        selections=(Selection("orders"),),
    )
    assert len(landed) == 1
    rel = relative_file(TENANT, SOURCE, VERSION, "orders")
    assert landed[0].path == str(rel)
    return (
        root,
        ext,
        FileBinding(root, TENANT, SOURCE, VERSION, DATASET, "orders", inspect_file(root, rel)),
    )


class Metadata:
    def __init__(self, binding: FileBinding) -> None:
        self.rows = [
            {
                "id": DATASET,
                "name": "orders",
                "space": "raw",
                "updated_at": NOW,
                "physical": json.dumps(
                    {"file_version_id": str(VERSION), "path": str(binding.relative)}
                ),
                "required_filters": [],
                "row_estimate": 2,
                "version_id": VERSION,
                "source_id": SOURCE,
                "source_type": "file",
                "status": "ready",
            }
        ]
        self.sources = [{"id": SOURCE, "config_version": 1}]

    async def fetch(self, sql: str, *args: Any) -> Any:
        assert args == (TENANT,)
        return self.rows if "df.datasets" in sql else self.sources


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:E-01")
async def test_real_native_file_binding_and_monotonic_publisher(
    file_snapshot: tuple[Path, Path, FileBinding],
) -> None:
    root, ext, binding = file_snapshot
    cache = InstanceCache(CacheLimits(512))
    engine = AsyncSnapshotEngine(cache)
    runtime = ServerSnapshotRuntime(root, ext, cache, engine)
    registry = TrustedCatalogRegistry(runtime)
    publisher = FileCatalogPublisher(registry)
    meta = Metadata(binding)
    snap = Snapshot(
        PolicyPrincipal(TENANT, "member", "sql", UUID(int=15), policy_version=1), (), (DS,)
    )
    try:
        await publisher.refresh(cast(Tx, meta), TENANT, snap)
        first = registry.snapshot(TENANT)
        entry = first.entries["raw.orders"]
        assert entry.file == binding and first.generation == 1
        await publisher.refresh(cast(Tx, meta), TENANT, snap)
        assert registry.snapshot(TENANT).generation == 1
        query = await engine.query(
            QueryContext(TENANT, 1, uuid4()),
            f'SELECT id FROM temp.main."{binding.name}" WHERE region=$region',  # noqa: S608
            {"region": "east"},
            max_rows=2,
            timeout_s=2,
            files=(binding,),
            max_bytes=128,
        )
        assert query.rows == ((1,),)
        with cache.acquire(TENANT, 1) as lease:
            assert lease.cursor.execute(
                "SELECT count(*) FROM duckdb_views() WHERE view_name=?", [binding.name]
            ).fetchone() == (0,)
        newer = replace(snap, principal=replace(snap.principal, policy_version=2))
        await publisher.refresh(cast(Tx, meta), TENANT, newer)
        assert registry.snapshot(TENANT).generation == 2
        with pytest.raises(GatewayError, match="engine_unavailable"):
            await publisher.refresh(cast(Tx, meta), TENANT, snap)
        with pytest.raises(EngineUnavailable):
            cache.acquire(TENANT, 1)
        meta.rows[0]["physical"] = json.dumps(
            {"file_version_id": str(VERSION), "path": "../../etc/passwd"}
        )
        await publisher.refresh(cast(Tx, meta), TENANT, newer)
        assert not registry.snapshot(TENANT).entries
        assert registry.snapshot(TENANT).generation == 3
        with pytest.raises(GatewayError, match="engine_unavailable"):
            await publisher.refresh(cast(Tx, meta), uuid4(), newer)
    finally:
        assert runtime.close()


@pytest.mark.security
@pytest.mark.req("07:E-32")
def test_file_identity_symlink_writable_wrong_tenant_and_bad_name(
    file_snapshot: tuple[Path, Path, FileBinding],
) -> None:
    root, _, binding = file_snapshot
    check_bindings(TENANT, (binding,))
    with pytest.raises(EngineUnavailable):
        check_bindings(uuid4(), (binding,))
    with pytest.raises(EngineUnavailable):
        check_bindings(TENANT, (binding, binding))
    with pytest.raises(EngineUnavailable):
        relative_file(TENANT, SOURCE, VERSION, "../etc")
    with pytest.raises(EngineUnavailable):
        inspect_file(root, Path("../escape"))
    binding.path.chmod(0o600)
    with pytest.raises(EngineUnavailable):
        check_bindings(TENANT, (binding,))
    binding.path.chmod(0o400)
    with pytest.raises(EngineUnavailable):
        check_bindings(TENANT, (binding,))
    moved = binding.path.with_suffix(".other")
    binding.path.rename(moved)
    binding.path.symlink_to(moved)
    with pytest.raises(EngineUnavailable, match="symlink"):
        inspect_file(root, binding.relative)
    binding.path.unlink()
    moved.rename(binding.path)


def test_container_memory_limit_never_host_guess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(assembly, "measured_memory_limit_bytes", lambda: 2 * 1024**3)
    assert container_memory_mib() == 2048
    monkeypatch.setattr(assembly, "measured_memory_limit_bytes", lambda: None)
    assert container_memory_mib() is None
    monkeypatch.setattr(assembly, "measured_memory_limit_bytes", lambda: 1024**2 - 1)
    assert container_memory_mib() is None


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:E-32")
async def test_publisher_never_readmits_changed_version_after_metadata_disappears(
    file_snapshot: tuple[Path, Path, FileBinding],
) -> None:
    root, ext, binding = file_snapshot
    cache = InstanceCache(CacheLimits(512))
    engine = AsyncSnapshotEngine(cache)
    runtime = ServerSnapshotRuntime(root, ext, cache, engine)
    registry = TrustedCatalogRegistry(runtime)
    publisher = FileCatalogPublisher(registry)
    meta = Metadata(binding)
    snap = Snapshot(
        PolicyPrincipal(TENANT, "member", "sql", UUID(int=15), policy_version=1), (), (DS,)
    )
    try:
        await publisher.refresh(cast(Tx, meta), TENANT, snap)
        original = meta.rows.copy()
        meta.rows = []
        await publisher.refresh(cast(Tx, meta), TENANT, snap)
        assert not registry.snapshot(TENANT).entries
        binding.path.chmod(0o600)
        binding.path.chmod(0o400)
        meta.rows = original
        with pytest.raises(GatewayError, match="immutable snapshot changed"):
            await publisher.refresh(cast(Tx, meta), TENANT, snap)
    finally:
        assert runtime.close()


def test_assembly_explicit_budget_and_no_limit_failclosed(
    file_snapshot: tuple[Path, Path, FileBinding],
) -> None:
    from datafoundation.config import Role, Settings, load_settings
    from datafoundation.gateway.assembly import create_query_assembly
    from datafoundation.store import Database
    from tests.support.env import base_env

    root, ext, _ = file_snapshot
    base = load_settings(base_env(DF_ENGINE_MEMORY_BUDGET="512MiB"), Role.SERVER)
    settings = Settings(base.role, {**base.values, "DF_DATA_DIR": str(root)})
    assembly = create_query_assembly(settings, cast(Database, object()), ext)
    assert assembly.service.publisher is not None
    assert assembly.close()
    without = Settings(base.role, {**base.values, "DF_ENGINE_MEMORY_BUDGET": None})
    with pytest.raises(EngineUnavailable, match="container limit"):
        create_query_assembly(without, cast(Database, object()), ext)
