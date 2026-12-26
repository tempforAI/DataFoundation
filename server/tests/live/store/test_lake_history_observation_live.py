"""Reserved synthetic native metadata witness, not a backup acceptance gate."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4

import asyncpg
import duckdb
import pytest

from datafoundation.config import Secret
from datafoundation.engine.lake_mount import (
    initialize_reserved_local_lake,
    open_reserved_local_lake,
)
from datafoundation.store import Database, Tx
from datafoundation.store.lake_backup_inventory import LakeInventoryInvalid
from datafoundation.store.lake_backup_refs import (
    FileReference,
    fingerprint_reference,
    inspect_catalog_shape,
    retained_reference_inventory_unavailable,
)
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_history_observation import observe_history
from datafoundation.store.lake_prepare import prepare_local_lake
from datafoundation.store.lake_provision import provision_local_catalog
from datafoundation.store.selfcheck import check_admin_connection
from tests.live.engine.test_lake_native_mount import _settings, _spec
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy, _seed
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, migrated_db, with_db  # noqa: F401

pytestmark = [pytest.mark.live, pytest.mark.security]
_PUBLIC = frozenset(
    {
        "data_file",
        "data_file_size_bytes",
        "delete_file",
        "delete_file_size_bytes",
    }
)


def _refs(
    con: duckdb.DuckDBPyConnection,
    tenant: UUID,
    root: Path,
) -> tuple[tuple[str, int], ...]:
    columns = con.execute(
        "DESCRIBE SELECT * FROM ducklake_list_files('lake', 'reference_fixture', schema => 'raw')"
    ).fetchall()
    names = {row[0] for row in columns}
    # Only dictionary names/types, never path/row/key values.
    print("locked_public_reference_shape", tuple((row[0], row[1]) for row in columns))
    assert _PUBLIC <= names, "locked reference column shape unproved"
    refs: dict[str, int] = {}
    rows = con.execute(
        "SELECT data_file,data_file_size_bytes,delete_file,delete_file_size_bytes FROM "
        "ducklake_list_files('lake', 'reference_fixture', schema => 'raw')"
    ).fetchall()
    for data_path, data_size, delete_path, delete_size in rows:
        for path, size in ((data_path, data_size), (delete_path, delete_size)):
            if path is None and size is None:
                continue
            assert type(path) is str and type(size) is int and size > 0
            candidate = Path(path)
            assert candidate.is_absolute()
            relative = candidate.relative_to(root).as_posix()
            ref = FileReference(tenant, relative, size)
            assert refs.get(ref.path, size) == size
            refs[ref.path] = size
    return tuple(sorted(refs.items()))


def test_reserved_native_retained_history_hypothesis(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    meta: MetaDb = request.getfixturevalue("migrated_db")
    ext = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions")).resolve()
    if not ext.is_dir():
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("locked native lake extension fixture missing")
        pytest.skip("locked native lake extension fixture missing")
    master = Secret(random_key())
    tenant, b, c = (uuid4() for _ in range(3))
    identity = LakeCatalogIdentity(tenant)
    settings = _settings(meta, master)
    for area in ("lake", "files"):
        (tmp_path / area / str(tenant)).mkdir(parents=True, mode=0o700)

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, tenant, b, c)
        try:
            result = await provision_local_catalog(
                meta.owner_secret,
                runtime_db=db,
                master_key=master,
                tenant_id=tenant,
                explicit_operator_request=True,
            )
            assert result.status == "provisioning"
            await meta.owner_fetch(
                "UPDATE df.tenant_lake_catalogs SET data_inlining_row_limit=0 "
                "WHERE tenant_id=$1 RETURNING tenant_id",
                tenant,
            )
            prepared = await prepare_local_lake(
                db,
                settings,
                tenant,
                intent="initialize",
                reserved_native_test=True,
            )
            await initialize_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared)
            await meta.owner_fetch(
                "UPDATE df.tenant_lake_catalogs SET status='active', "
                "provisioned_at=clock_timestamp() WHERE tenant_id=$1 RETURNING tenant_id",
                tenant,
            )
            prepared = await prepare_local_lake(
                db,
                settings,
                tenant,
                intent="open",
                reserved_native_test=True,
            )
            observed: dict[str, int] = {}
            async with open_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared) as con:
                con.execute("CREATE SCHEMA lake.raw")
                con.execute("CREATE TABLE lake.raw.reference_fixture(id BIGINT)")
                con.execute("INSERT INTO lake.raw.reference_fixture VALUES (1),(2),(3)")
                before = con.execute(
                    "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                ).fetchone()
                assert before is not None
                first = _refs(con, tenant, tmp_path)
                assert first
                observed.update(first)
                con.execute("INSERT INTO lake.raw.reference_fixture VALUES (4),(5)")
                for name, size in _refs(con, tenant, tmp_path):
                    if observed.get(name, size) != size:
                        raise LakeInventoryInvalid()
                    observed[name] = size
                con.execute("DELETE FROM lake.raw.reference_fixture WHERE id=2")
                after = con.execute(
                    "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                ).fetchone()
                assert after is not None and after[0] > before[0]
                delete_count = con.execute(
                    "SELECT count(*) FROM ducklake_list_files('lake', 'reference_fixture', "
                    "schema => 'raw') WHERE delete_file IS NOT NULL"
                ).fetchone()
                assert delete_count is not None and delete_count[0] > 0
                retained = con.execute(
                    "SELECT snapshot_id FROM ducklake_snapshots('lake') ORDER BY snapshot_id"
                ).fetchall()
                assert (before[0],) in retained and (after[0],) in retained
                for name, size in _refs(con, tenant, tmp_path):
                    if observed.get(name, size) != size:
                        raise LakeInventoryInvalid()
                    observed[name] = size
            # Native observations alone do not prove owner T consistency.
            owner = await asyncpg.connect(meta.owner_dsn)
            try:
                async with owner.transaction(isolation="repeatable_read", readonly=True):
                    tx = Tx(owner)
                    await check_admin_connection(tx)
                    shape = await inspect_catalog_shape(tx, identity, meta.name)
                    snapshot = await tx.fetchval("SELECT pg_export_snapshot()")
                    assert isinstance(snapshot, str) and snapshot
                    print(
                        "locked_catalog_shape",
                        tuple(
                            (
                                column.relation,
                                column.column,
                                column.type_oid,
                                column.ordinal,
                                column.nullable,
                            )
                            for column in shape.columns
                        ),
                    )
                    assert shape == await inspect_catalog_shape(tx, identity, meta.name)
                    history = await observe_history(
                        tx, identity, meta.name, trusted_data_root=PurePosixPath(tmp_path)
                    )
                    # Compare direct owner-T hypothesis to all prior native
                    # synthetic snapshots. Never expose private paths on a red.
                    direct = {ref.path: ref.size for ref in history.references}
                    if direct != observed or history.retained_snapshots != tuple(
                        r[0] for r in retained
                    ):
                        raise LakeInventoryInvalid()
                    assert not history.approval_issued
                    root = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        for name, size in sorted(observed.items()):
                            ref = FileReference(tenant, name, size)
                            actual = fingerprint_reference(root, ref, expected_uid=os.geteuid())
                            assert actual.size == size and len(actual.sha256) == 64
                    finally:
                        os.close(root)
                    with pytest.raises(LakeInventoryInvalid):
                        retained_reference_inventory_unavailable()
            finally:
                await owner.close()
        finally:
            await _drop_roles(meta, identity)

    run(with_db(meta, body))
