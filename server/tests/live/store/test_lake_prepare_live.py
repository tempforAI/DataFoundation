"""Actual SCRAM role, identity, metadata CAS and dedicated initialization guard."""

from __future__ import annotations

import os
from urllib.parse import quote
from uuid import UUID, uuid4

import asyncpg
import pytest

from datafoundation.config import Role, Secret, Settings, load_settings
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
from tests.support.metadb import NS_OWNER, MetaCluster, MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


def _settings(meta: MetaDb, master: Secret, role: Role = Role.WORKER) -> Settings:
    return load_settings(
        base_env(
            db_url=meta.app_dsn + "?sslmode=disable",
            admin_url=meta.owner_dsn,
            DF_MASTER_KEY=master.reveal(),
            DF_TIER="2",
            DF_JOBS_EMBEDDED="false",
        ),
        role,
        phase=2,
    )


async def _create(meta: MetaDb, db: Database, master: Secret, tenant: UUID) -> None:
    result = await provision_local_catalog(
        meta.owner_secret,
        runtime_db=db,
        master_key=master,
        tenant_id=tenant,
        explicit_operator_request=True,
    )
    assert result.status == "provisioning"


async def _prepare(db: Database, settings: Settings, tenant: UUID) -> PreparedLakeCatalog:
    return await prepare_local_lake(
        db, settings, tenant, intent="initialize", reserved_native_test=True
    )


def test_prepared_one_use_guard_fresh_metadata_and_real_guard_loss(migrated_db: MetaDb) -> None:
    meta = migrated_db
    master = Secret(random_key())
    a, b, c = (uuid4() for _ in range(3))
    identities = tuple(map(LakeCatalogIdentity, (a, b, c)))

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, a, b, c)
        await _create(meta, db, master, a)
        settings = _settings(meta, master)
        first: PreparedLakeCatalog | None = None
        contender: PreparedLakeCatalog | None = None
        second: PreparedLakeCatalog | None = None
        try:
            first = await _prepare(db, settings, a)
            with pytest.raises(LakePreparationError, match="not_consumed"):
                await first.assert_current()
            material = await first.take()
            assert material.intent == "initialize" and material.identity.tenant_id == a
            assert material.role == "worker"
            assert material.role_oid == material.schema_owner_oid
            assert material.sslmode == "disable" and material.hostaddr == "127.0.0.1"
            if material.password.reveal() in repr(material):
                raise AssertionError("synthetic prepared credential disclosed")
            await first.assert_current()
            with pytest.raises(LakePreparationError, match="consumed"):
                await first.take()
            contender = await _prepare(db, settings, a)
            with pytest.raises(LakePreparationError, match="initialization_busy"):
                await contender.take()
            with pytest.raises(LakePreparationError, match="native_close_unconfirmed"):
                await first.aclose(native_closed=False)
            # No metadata row lock spans native ownership. A real mutation
            # commits while the role session guard is held, then CAS refuses.
            async with db.in_tenant(a) as tx:
                await tx.execute(
                    "UPDATE df.tenant_lake_catalogs SET data_inlining_row_limit=20 "
                    "WHERE tenant_id=$1",
                    a,
                )
            with pytest.raises(LakePreparationError, match="changed"):
                await first.assert_current()
            third = await _prepare(db, settings, a)
            try:
                with pytest.raises(LakePreparationError, match="initialization_busy"):
                    await third.take()
            finally:
                await third.aclose(native_closed=True)
            await first.aclose(native_closed=True)
            # Dedicated launcher may exercise real verify-full TLS against its
            # own synthetic PG certificate; never claims a production CA proof.
            ca = os.environ.get("DF_TEST_SYNTHETIC_LAKE_CA")
            wrong_ca = os.environ.get("DF_TEST_SYNTHETIC_LAKE_WRONG_CA")
            if ca and wrong_ca:
                await _create(meta, db, master, b)
                tls_settings = load_settings(
                    base_env(
                        db_url=meta.app_dsn
                        + "?sslmode=verify-full&sslrootcert="
                        + quote(ca, safe=""),
                        admin_url=meta.owner_dsn,
                        DF_MASTER_KEY=master.reveal(),
                        DF_TIER="2",
                        DF_JOBS_EMBEDDED="false",
                    ),
                    Role.WORKER,
                    phase=2,
                )
                tls = await _prepare(db, tls_settings, b)
                try:
                    tls_material = await tls.take()
                    assert tls_material.sslmode == "verify-full" and tls_material.ca_pem is not None
                    assert tls._guard is not None
                    assert (
                        await tls._guard.conn.fetchval(
                            "SELECT ssl FROM pg_catalog.pg_stat_ssl "
                            "WHERE pid=pg_catalog.pg_backend_pid()"
                        )
                        is True
                    )
                    await tls.assert_current()
                finally:
                    await tls.aclose(native_closed=True)
                wrong_settings = load_settings(
                    base_env(
                        db_url=meta.app_dsn
                        + "?sslmode=verify-full&sslrootcert="
                        + quote(wrong_ca, safe=""),
                        admin_url=meta.owner_dsn,
                        DF_MASTER_KEY=master.reveal(),
                        DF_TIER="2",
                        DF_JOBS_EMBEDDED="false",
                    ),
                    Role.WORKER,
                    phase=2,
                )
                wrong_tls = await _prepare(db, wrong_settings, b)
                try:
                    with pytest.raises(LakePreparationError, match="origin_unverified"):
                        await wrong_tls.take()
                finally:
                    await wrong_tls.aclose(native_closed=True)
            second = await _prepare(db, settings, a)
            assert (await second.take()).data_inlining_row_limit == 20
            guard = second._guard
            assert guard is not None
            pid = guard.conn.get_server_pid()
            control = await asyncpg.connect(meta.super_dsn)
            try:
                assert await control.fetchval("SELECT pg_terminate_backend($1)", pid)
                # Actual terminated guard backend, not a mocked failure result.
                import asyncio

                for _ in range(50):
                    if not await control.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE pid=$1)", pid
                    ):
                        break
                    await asyncio.sleep(0.01)
            finally:
                await control.close()
            with pytest.raises(LakePreparationError, match="guard_lost"):
                await second.assert_current()
            with pytest.raises(LakePreparationError, match="consumed"):
                await second.take()
            # No automatic retry/active marking after guard loss; native exit
            # would have to be independently confirmed by its consumer.
            async with db.in_tenant(a) as tx:
                assert (
                    await tx.fetchval("SELECT status FROM df.tenant_lake_catalogs")
                    == "provisioning"
                )
                assert (
                    await tx.fetchval("SELECT provisioned_at FROM df.tenant_lake_catalogs") is None
                )
        finally:
            for prepared in (first, contender, second):
                if prepared is not None:
                    await prepared.aclose(native_closed=True)
            await _drop_roles(meta, *identities)

    run(with_db(meta, body))


def test_wrong_intent_stale_envelope_and_nonempty_schema(migrated_db: MetaDb) -> None:
    meta = migrated_db
    master = Secret(random_key())
    a, b, c = (uuid4() for _ in range(3))
    ia, ib, ic = map(LakeCatalogIdentity, (a, b, c))

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, a, b, c)
        await _create(meta, db, master, a)
        await _create(meta, db, master, b)
        settings = _settings(meta, master)
        try:
            with pytest.raises(LakePreparationError, match="catalog_unavailable"):
                await prepare_local_lake(db, settings, a, intent="open", reserved_native_test=True)
            with pytest.raises(LakePreparationError, match="catalog_unavailable"):
                await _prepare(db, settings, c)
            stale = await _prepare(db, settings, a)
            # A credential envelope update even with the same version cannot
            # silently be used; the complete row snapshot is compared.
            async with db.in_tenant(a) as tx:
                await tx.execute(
                    """UPDATE df.sealed_secrets SET updated_at=clock_timestamp()
                       WHERE owner_kind='lake_catalog_password' AND tenant_id=$1""",
                    a,
                )
            with pytest.raises(LakePreparationError, match="changed"):
                await stale.take()
            await stale.aclose(native_closed=True)
            # Known valid A envelope copied to B with B owner ids: real GCM AAD
            # rejects before any B lake-role connection.
            conn = await asyncpg.connect(meta.owner_dsn)
            try:
                await conn.execute(
                    """UPDATE df.sealed_secrets b SET wrapped_dek=a.wrapped_dek,
                         dek_nonce=a.dek_nonce,nonce=a.nonce,ciphertext=a.ciphertext
                       FROM df.sealed_secrets a
                       WHERE a.tenant_id=$1 AND b.tenant_id=$2""",
                    a,
                    b,
                )
                wrong = await _prepare(db, settings, b)
                with pytest.raises(LakePreparationError, match="credential_invalid"):
                    await wrong.take()
                await wrong.aclose(native_closed=True)
                await conn.execute(f'CREATE TABLE "{ia.metadata_schema}".existing(id integer)')
                nonempty = await _prepare(db, settings, a)
                with pytest.raises(LakePreparationError, match="initialization_not_empty"):
                    await nonempty.take()
                await nonempty.aclose(native_closed=True)
                # Synthetic fixture ONLY: prove active-read path without
                # claiming native initialization or activating product state.
                await conn.execute(
                    """UPDATE df.tenant_lake_catalogs SET status='active',
                         provisioned_at=clock_timestamp() WHERE tenant_id=$1""",
                    a,
                )
                read = await prepare_local_lake(
                    db,
                    _settings(meta, master, Role.SERVER),
                    a,
                    intent="open",
                    reserved_native_test=True,
                )
                try:
                    read_material = await read.take()
                    assert read_material.intent == "open" and read_material.role == "server"
                    assert read._guard is None
                    await read.assert_current()
                finally:
                    await read.aclose(native_closed=True)
            finally:
                await conn.close()
        finally:
            await _drop_roles(meta, ia, ib, ic)

    run(with_db(meta, body))


def test_wrong_same_cluster_database_is_rejected_before_tenant_login(
    migrated_db: MetaDb, meta_cluster: MetaCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta = migrated_db
    master = Secret(random_key())
    a, b, c = (uuid4() for _ in range(3))
    identities = tuple(map(LakeCatalogIdentity, (a, b, c)))
    with meta_cluster.database(NS_OWNER) as foreign:

        async def body(db: Database) -> None:
            await _logging_policy(meta)
            await _seed(meta, master, a, b, c)
            await _create(meta, db, master, a)
            # Tenant envelope must not be decrypted for a different actual DB.
            # This spy only forbids the real decrypt operation, not identity checks.
            from unittest.mock import Mock

            from datafoundation.store import lake_prepare

            unseal = Mock(side_effect=AssertionError("unexpected tenant credential decrypt"))
            monkeypatch.setattr(lake_prepare, "unseal", unseal)
            prepared = await _prepare(db, _settings(foreign, master), a)
            try:
                with pytest.raises(LakePreparationError, match="identity_unverified"):
                    await prepared.take()
                unseal.assert_not_called()
            finally:
                await prepared.aclose(native_closed=True)
                await _drop_roles(meta, *identities)

        run(with_db(meta, body))
