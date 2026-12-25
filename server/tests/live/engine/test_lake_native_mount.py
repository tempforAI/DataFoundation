"""Actual reserved C mount through B, one-use prepare and locked factory."""

from __future__ import annotations

import os
import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

import asyncpg
import duckdb
import pytest

from datafoundation.config import Role, Secret, Settings, load_settings
from datafoundation.engine import lake_mount
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec, open_locked_snapshot
from datafoundation.engine.lake_mount import (
    initialize_reserved_local_lake,
    open_reserved_local_lake,
    open_reserved_readonly_worker_lake,
)
from datafoundation.engine.lake_path import open_verified_lake_paths
from datafoundation.store import Database
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import (
    LakePreparationError,
    PreparedLakeCatalog,
    prepare_local_lake,
)
from datafoundation.store.lake_provision import provision_local_catalog
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy, _seed
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, migrated_db, with_db  # noqa: F401

pytestmark = [pytest.mark.live, pytest.mark.security]


def _settings(
    meta: MetaDb, master: Secret, role: Role = Role.WORKER, *, ca: str | None = None
) -> Settings:
    return load_settings(
        base_env(
            db_url=meta.app_dsn
            + (
                "?sslmode=disable"
                if ca is None
                else "?sslmode=verify-full&sslrootcert=" + quote(ca, safe="")
            ),
            admin_url=meta.owner_dsn,
            DF_MASTER_KEY=master.reveal(),
            DF_TIER="2",
            DF_JOBS_EMBEDDED="false",
        ),
        role,
        phase=2,
    )


def _spec(root: Path, extensions: Path, tenant: UUID) -> SnapshotSpec:
    job = uuid4()
    (root / "tmp" / "worker" / str(tenant) / str(job)).mkdir(parents=True, mode=0o700)
    return SnapshotSpec(
        root,
        extensions,
        tenant,
        role="worker",
        job_id=job,
        memory_mib=512,
        threads=2,
        temp_quota_mib=128,
        preload=("postgres", "ducklake"),
    )


async def _native_negative(
    spec: SnapshotSpec,
    prepared: PreparedLakeCatalog,
    wrong_ca: bytes,
) -> None:
    """Actual scanner-only negative with a test-owned forged TLS material.

    The normal trusted preparation would reject the bad endpoint before
    revealing material. Here the valid proof is otherwise exact and no
    product path is weakened: verify-full is still forced in the scanner.
    """
    material = await prepared.take()
    changed = replace(material, sslmode="verify-full", ca_pem=wrong_ca)
    application = "df-lake-c-" + uuid4().hex
    ca = lake_mount._PrivateCA.create(wrong_ca)
    closed = False
    try:
        with open_verified_lake_paths(spec.data_dir, material.identity, spec.role) as witness:
            binding = lake_mount._NativeLake(changed, witness, application, ca)
            with pytest.raises(EngineUnavailable) as rejected:
                con = open_locked_snapshot(spec, lake_mount=binding)
                con.close()
            assert type(rejected.value) is EngineUnavailable  # no unknown cleanup
            await lake_mount._attest(material, application, witness, closed=True)
            await prepared.assert_current()
            closed = True
            assert ca.path.is_file()
        pg_log = os.environ.get("DF_TEST_SYNTHETIC_LAKE_PG_LOG")
        if pg_log:
            # The test launcher enables log_connections. A rejected TLS peer
            # must never be authorized as this synthetic native nonce.
            assert application not in Path(pg_log).read_text()
    finally:
        if closed:
            await prepared.aclose(native_closed=True)
            ca.close()
    assert not ca.directory.exists()


def test_actual_reserved_native_lake_two_tenants(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Don't put MetaDb's synthetic DSN-bearing repr in pytest call headers.
    meta: MetaDb = request.getfixturevalue("migrated_db")
    ext = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions")).resolve()
    if not ext.is_dir():
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("locked native lake extension fixture missing")
        pytest.skip("locked native lake extension fixture missing")
    master = Secret(random_key())
    a, b, c = (uuid4() for _ in range(3))
    ia, ib = (LakeCatalogIdentity(a), LakeCatalogIdentity(b))
    ca_path = os.environ.get("DF_TEST_SYNTHETIC_LAKE_CA")
    wrong_ca_path = os.environ.get("DF_TEST_SYNTHETIC_LAKE_WRONG_CA")
    wrong_ip = os.environ.get("DF_TEST_SYNTHETIC_LAKE_WRONG_IP") == "1"
    assert bool(ca_path) == bool(wrong_ca_path)
    if wrong_ip:
        assert ca_path and wrong_ca_path
    settings = _settings(meta, master, ca=ca_path)
    owned_ca_paths: list[Path] = []
    actual_create = lake_mount._PrivateCA.create

    def observe_create(pem: bytes) -> lake_mount._PrivateCA:
        item = actual_create(pem)
        owned_ca_paths.append(item.path)
        assert item.directory.stat().st_mode & 0o777 == 0o700
        assert item.path.stat().st_mode & 0o777 == 0o600
        return item

    monkeypatch.setattr(lake_mount._PrivateCA, "create", staticmethod(observe_create))
    for tenant in (a, b):
        for area in ("lake", "files"):
            (tmp_path / area / str(tenant)).mkdir(parents=True, mode=0o700)

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, a, b, c)
        try:
            for tenant in (a, b):
                result = await provision_local_catalog(
                    meta.owner_secret,
                    runtime_db=db,
                    master_key=master,
                    tenant_id=tenant,
                    explicit_operator_request=True,
                )
                assert result.status == "provisioning"
                if ca_path and wrong_ca_path and tenant == a:
                    # An ambient good CA must not rescue an explicitly wrong
                    # configured trust anchor. Wrong-IP SAN is a second actual
                    # PG certificate fixture run, not a DNS/SNI claim.
                    rejected_settings = _settings(
                        meta, master, ca=ca_path if wrong_ip else wrong_ca_path
                    )
                    wrong = await prepare_local_lake(
                        db,
                        rejected_settings,
                        tenant,
                        intent="initialize",
                        reserved_native_test=True,
                    )
                    with pytest.raises(LakePreparationError, match="origin_unverified"):
                        await initialize_reserved_local_lake(_spec(tmp_path, ext, tenant), wrong)
                    native_settings = _settings(meta, master) if wrong_ip else settings
                    prepared_negative = await prepare_local_lake(
                        db, native_settings, tenant, intent="initialize", reserved_native_test=True
                    )
                    await _native_negative(
                        _spec(tmp_path, ext, tenant),
                        prepared_negative,
                        Path(ca_path if wrong_ip else wrong_ca_path).read_bytes(),
                    )
                    if wrong_ip:
                        print("actual wrong-IP SAN: strict role and native scanner both refused")
                        return
                prepared = await prepare_local_lake(
                    db,
                    settings,
                    tenant,
                    intent="initialize",
                    reserved_native_test=True,
                )
                await initialize_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared)
                async with db.in_tenant(tenant) as tx:
                    state = await tx.fetchrow(
                        "SELECT status,provisioned_at FROM df.tenant_lake_catalogs"
                    )
                    assert state is not None and tuple(state.values()) == ("provisioning", None)
                # Actual native catalog now exists, so the initialize-only path
                # cannot be reused even while tenant metadata is provisioning.
                repeated = await prepare_local_lake(
                    db,
                    settings,
                    tenant,
                    intent="initialize",
                    reserved_native_test=True,
                )
                with pytest.raises(LakePreparationError, match="initialization_not_empty"):
                    await initialize_reserved_local_lake(_spec(tmp_path, ext, tenant), repeated)

            # Explicit synthetic fixture-only metadata update. The component
            # never writes an active status or advertises runtime availability.
            owner = await asyncpg.connect(meta.owner_dsn)
            try:
                await owner.execute(
                    """UPDATE df.tenant_lake_catalogs SET status='active',
                       provisioned_at=clock_timestamp() WHERE tenant_id=ANY($1::uuid[])""",
                    [a, b],
                )
            finally:
                await owner.close()

            for tenant, marker in ((a, 11), (b, 22)):
                prepared = await prepare_local_lake(
                    db,
                    settings,
                    tenant,
                    intent="open",
                    reserved_native_test=True,
                )
                own = tmp_path / "lake" / str(tenant)
                foreign = tmp_path / "lake" / str(b if tenant == a else a)
                async with open_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared) as con:
                    assert con.execute(
                        "SELECT current_setting('lock_configuration')"
                    ).fetchone() == (True,)
                    assert con.execute(
                        "SELECT current_setting('enable_external_access')"
                    ).fetchone() == (False,)
                    con.execute("CREATE SCHEMA lake.raw")
                    con.execute("CREATE TABLE lake.raw.orders(id INTEGER)")
                    con.execute("INSERT INTO lake.raw.orders SELECT ? FROM range(5)", [marker])
                    assert not list(own.rglob("*.parquet"))  # explicit 10-row inline behavior
                    con.execute("INSERT INTO lake.raw.orders SELECT ? FROM range(20)", [marker])
                    assert con.execute(
                        "SELECT count(*),sum(id) FROM lake.raw.orders"
                    ).fetchone() == (
                        25,
                        marker * 25,
                    )
                    assert list(own.rglob("*.parquet"))
                    target = str(foreign / "blocked.parquet")
                    with pytest.raises(duckdb.Error):
                        con.execute("COPY (SELECT 123) TO '" + target.replace("'", "''") + "'")
                    assert not Path(target).exists()
                # Reopen existing catalog with false, preserving markers.
                prepared = await prepare_local_lake(
                    db,
                    settings,
                    tenant,
                    intent="open",
                    reserved_native_test=True,
                )
                async with open_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared) as con:
                    assert con.execute("SELECT sum(id) FROM lake.raw.orders").fetchone() == (
                        marker * 25,
                    )

            # Explicit worker reader is distinct from the default RW worker
            # and from the server's mandatory readonly OS volume. It is a
            # trusted native catalog-read capability, not arbitrary user SQL.
            for tenant, marker in ((a, 11), (b, 22)):
                own = tmp_path / "lake" / str(tenant)
                before = {p.relative_to(own) for p in own.rglob("*.parquet")}
                prepared = await prepare_local_lake(
                    db, settings, tenant, intent="open", reserved_native_test=True
                )
                async with open_reserved_readonly_worker_lake(
                    _spec(tmp_path, ext, tenant), prepared
                ) as con:
                    assert con.execute(
                        "SELECT readonly FROM duckdb_databases() WHERE database_name='lake'"
                    ).fetchone() == (True,)
                    assert con.execute(
                        "SELECT count(*),sum(id) FROM lake.raw.orders"
                    ).fetchone() == (
                        25,
                        marker * 25,
                    )
                    snapshot = con.execute(
                        "SELECT snapshot_id FROM lake.snapshots() ORDER BY snapshot_id DESC LIMIT 1"
                    ).fetchone()
                    assert snapshot is not None and type(snapshot[0]) is int and snapshot[0] >= 0
                    assert con.execute(
                        f"SELECT sum(id) FROM lake.raw.orders AT (VERSION => {snapshot[0]})"  # noqa: S608
                    ).fetchone() == (marker * 25,)
                    for statement in (
                        "INSERT INTO lake.raw.orders VALUES (999)",
                        "UPDATE lake.raw.orders SET id=999",
                        "DELETE FROM lake.raw.orders",
                        "ALTER TABLE lake.raw.orders ADD COLUMN bad INTEGER",
                        "CREATE TABLE lake.raw.bad(id INTEGER)",
                        "DROP TABLE lake.raw.orders",
                        "CREATE SCHEMA lake.bad",
                        "CALL lake.set_option('parquet_compression','snappy')",
                        "CALL ducklake_flush_inlined_data('lake')",
                    ):
                        with pytest.raises(duckdb.Error):
                            con.execute(statement)
                    assert con.execute("SELECT sum(id) FROM lake.raw.orders").fetchone() == (
                        marker * 25,
                    )
                assert {p.relative_to(own) for p in own.rglob("*.parquet")} == before
                # Existing default worker writer is unchanged and its
                # separately attested catalog metadata/options remain intact.
                prepared = await prepare_local_lake(
                    db, settings, tenant, intent="open", reserved_native_test=True
                )
                async with open_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared) as con:
                    assert con.execute(
                        "SELECT readonly FROM duckdb_databases() WHERE database_name='lake'"
                    ).fetchone() == (False,)
                    assert con.execute("SELECT sum(id) FROM lake.raw.orders").fetchone() == (
                        marker * 25,
                    )

            # A actual locked native mount cannot directly read B's local parquet.
            foreign_file = next((tmp_path / "lake" / str(b)).rglob("*.parquet"))
            prepared = await prepare_local_lake(
                db, settings, a, intent="open", reserved_native_test=True
            )
            async with open_reserved_local_lake(_spec(tmp_path, ext, a), prepared) as con:
                with pytest.raises(duckdb.Error):
                    con.execute("SELECT * FROM read_parquet(?)", [str(foreign_file)])

            # Tampered existing native catalog version is refused before any
            # attach or automatic migration. Restore only test-owned metadata.
            owner = await asyncpg.connect(meta.owner_dsn)
            try:
                await owner.execute(
                    f'UPDATE "{ia.metadata_schema}".ducklake_metadata SET value=$1 WHERE key=$2',  # noqa: S608
                    "1.0",
                    "version",
                )
                stale = await prepare_local_lake(
                    db, settings, a, intent="open", reserved_native_test=True
                )
                with pytest.raises(EngineUnavailable):
                    async with open_reserved_local_lake(_spec(tmp_path, ext, a), stale):
                        pytest.fail("different native catalog format must not be opened")
                assert (
                    await owner.fetchval(
                        f'SELECT value FROM "{ia.metadata_schema}".ducklake_metadata WHERE key=$1',  # noqa: S608
                        "version",
                    )
                    == "1.0"
                )
                await owner.execute(
                    f'UPDATE "{ia.metadata_schema}".ducklake_metadata SET value=$1 WHERE key=$2',  # noqa: S608
                    "1.1",
                    "version",
                )
                # Fresh metadata transitions during a real open must invalidate
                # before a successful return/guard release.
                old = await prepare_local_lake(
                    db, settings, a, intent="open", reserved_native_test=True
                )
                with pytest.raises(LakePreparationError, match="changed"):
                    async with open_reserved_local_lake(_spec(tmp_path, ext, a), old):
                        await owner.execute(
                            "UPDATE df.tenant_lake_catalogs SET updated_at=clock_timestamp() "
                            "WHERE tenant_id=$1",
                            a,
                        )
            finally:
                await owner.close()
            # The known-closed failed mount doesn't consume the one reservation.
            fresh = await prepare_local_lake(
                db, settings, a, intent="open", reserved_native_test=True
            )
            async with open_reserved_local_lake(_spec(tmp_path, ext, a), fresh) as con:
                assert con.execute("SELECT sum(id) FROM lake.raw.orders").fetchone() == (275,)

            # A different tenant's prepared proof cannot be used for this spec.
            mismatched = await prepare_local_lake(
                db,
                settings,
                b,
                intent="open",
                reserved_native_test=True,
            )
            with pytest.raises(EngineUnavailable):
                async with open_reserved_local_lake(_spec(tmp_path, ext, a), mismatched):
                    pytest.fail("cross-tenant material must never reach native")
            # Server material cannot be downgraded to worker role; actual
            # writable OS filesystem also rejects true server-role mounting.
            server_settings = _settings(meta, master, Role.SERVER, ca=ca_path)
            server_material = await prepare_local_lake(
                db,
                server_settings,
                a,
                intent="open",
                reserved_native_test=True,
            )
            with pytest.raises(EngineUnavailable):
                async with open_reserved_local_lake(_spec(tmp_path, ext, a), server_material):
                    pytest.fail("server material cannot enter worker native")
            server_material = await prepare_local_lake(
                db,
                server_settings,
                a,
                intent="open",
                reserved_native_test=True,
            )
            server_spec = SnapshotSpec(
                tmp_path, ext, a, role="server", preload=("postgres", "ducklake")
            )
            with pytest.raises(EngineUnavailable):
                async with open_reserved_local_lake(server_spec, server_material):
                    pytest.fail("OS writable server path cannot be mounted")
            assert not server_material._taken
        finally:
            await _drop_roles(meta, ia, ib)

    run(with_db(meta, body))
    assert all(not path.exists() for path in owned_ca_paths)
    if ca_path and not wrong_ip:
        pg_log = os.environ.get("DF_TEST_SYNTHETIC_LAKE_PG_LOG")
        if pg_log:
            assert re.search(r"application_name=df-lake-c-[0-9a-f]{32}", Path(pg_log).read_text())
        print(
            "actual verify-full IP SAN native sessions/CA lifetime", len(owned_ca_paths), "removed"
        )
