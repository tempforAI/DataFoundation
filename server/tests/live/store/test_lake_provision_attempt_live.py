"""Actual 0020 migration/RLS/journal CAS, synthetic DB only, no activation."""

from __future__ import annotations

from uuid import uuid4

import asyncpg
import pytest

from datafoundation.config import Secret
from datafoundation.store import Database
from datafoundation.store.key_epoch import canary_name
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_provision import provision_local_catalog
from datafoundation.store.migrate import load_migrations, migrate
from datafoundation.store.sealing import CANARY_PLAINTEXT, platform_aad, seal
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy, _seed
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, ns_empty_db, with_db  # noqa: F401

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_actual_0020_owner_only_and_legacy_preservation(request: pytest.FixtureRequest) -> None:
    meta: MetaDb = request.getfixturevalue("ns_empty_db")
    a, b, c, old = (uuid4() for _ in range(4))
    ia, ib, legacy = map(LakeCatalogIdentity, (a, b, old))
    master = Secret(random_key())

    async def body() -> None:
        files = [m for m in load_migrations() if m.version <= "0020_lake_provision_attempt"]
        assert files[-2].version == "0019_quality_binding"
        assert files[-1].version == "0020_lake_provision_attempt"
        await migrate(meta.owner_secret, "synthetic-before", files=files[:-1])
        owner = await asyncpg.connect(meta.owner_dsn)
        try:
            await owner.execute("INSERT INTO df.tenants(id,lake_enabled) VALUES($1,true)", old)
            await owner.execute(
                """INSERT INTO df.tenant_lake_catalogs
                   (tenant_id,metadata_schema,db_role,data_path,storage,status,provisioned_at)
                   VALUES($1,$2,$3,$4,'local','active',clock_timestamp())""",
                old,
                legacy.metadata_schema,
                legacy.db_role,
                legacy.local_data_path,
            )
        finally:
            await owner.close()

        # Actual forward migration and original repository selfcheck; no
        # history rewritten and the already-existing active label is preserved.
        report = await migrate(meta.owner_secret, "synthetic-after", files=files)
        assert report.applied == ("0020_lake_provision_attempt",)
        owner = await asyncpg.connect(meta.owner_dsn)
        try:
            labels = await owner.fetchrow(
                "SELECT status,provisioned_at IS NOT NULL AS stamped "
                "FROM df.tenant_lake_catalogs WHERE tenant_id=$1",
                old,
            )
            assert labels is not None and tuple(labels.values()) == ("active", True)
            assert await owner.fetchval("SELECT count(*) FROM df.lake_provision_generations") == 0
            assert await owner.fetchval("SELECT count(*) FROM df.lake_provision_attempts") == 0
        finally:
            await owner.close()

        async def exercise(db: Database) -> None:
            await _logging_policy(meta)
            await _seed(meta, master, a, b, c)
            owner = await asyncpg.connect(meta.owner_dsn)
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
                # Stable epoch deliberately enabled only in this synthetic
                # isolated fixture; migration itself starts legacy-unverified.
                await owner.execute(
                    """INSERT INTO df.key_epoch_canaries(kek_id,version,wrapped_dek,
                         dek_nonce,nonce,ciphertext)
                       SELECT kek_id,version,wrapped_dek,dek_nonce,nonce,ciphertext
                       FROM df.platform_secrets WHERE name='master_key_canary'"""
                )
                await owner.execute(
                    "UPDATE df.key_epoch_state SET phase='stable',active_kek_id=1,generation=2"
                )
                ga = await owner.fetchval("SELECT df.lake_provision_record_generation($1)", a)
                gb = await owner.fetchval("SELECT df.lake_provision_record_generation($1)", b)
                assert ga != gb and ga is not None and gb is not None
                with pytest.raises(asyncpg.CheckViolationError):
                    await owner.fetchval("SELECT df.lake_provision_record_generation($1)", old)
                for tenant in (a, b):
                    with pytest.raises(
                        asyncpg.CheckViolationError, match="lake activation unavailable"
                    ):
                        await owner.execute(
                            "UPDATE df.tenant_lake_catalogs SET status='active' WHERE tenant_id=$1",
                            tenant,
                        )
                attempt = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_claim($1,$2,'initialize')", a, ga
                )
                assert (
                    attempt is not None
                    and attempt["phase"] == "claimed"
                    and attempt["revision"] == 1
                )
                first = attempt["attempt_id"]
                with pytest.raises(asyncpg.CheckViolationError):
                    await owner.fetchrow(
                        "SELECT * FROM df.lake_provision_claim($1,$2,'initialize')", a, ga
                    )
                with pytest.raises(asyncpg.CheckViolationError):
                    await owner.fetchrow(
                        "SELECT * FROM df.lake_provision_mark_started($1,$2,$3,clock_timestamp())",
                        first,
                        1,
                        123,
                    )
                with pytest.raises(asyncpg.CheckViolationError):
                    await owner.execute(
                        "UPDATE df.lake_provision_attempts SET phase='ready',revision=2 "
                        "WHERE attempt_id=$1",
                        first,
                    )
                # Actual app role cannot write journal or manufacture active.
                app = await asyncpg.connect(meta.app_dsn)
                try:
                    await app.execute("SELECT set_config('app.tenant_id',$1,false)", str(a))
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await app.fetchval("SELECT count(*) FROM df.lake_provision_attempts")
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await app.execute(
                            "UPDATE df.lake_provision_attempts SET phase='ready' "
                            "WHERE attempt_id=$1",
                            first,
                        )
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await app.fetchrow(
                            "SELECT * FROM df.lake_provision_claim($1,$2,'initialize')", a, ga
                        )
                    with pytest.raises(
                        asyncpg.CheckViolationError, match="lake activation unavailable"
                    ):
                        await app.execute(
                            "UPDATE df.tenant_lake_catalogs SET status='active', "
                            "provisioned_at=clock_timestamp() "
                            "WHERE tenant_id=$1",
                            a,
                        )
                    assert (
                        await app.execute(
                            "UPDATE df.tenant_lake_catalogs SET status='active' WHERE tenant_id=$1",
                            b,
                        )
                        == "UPDATE 0"
                    )
                    # Existing, unregistered customer row retains old grants.
                    await app.execute("SELECT set_config('app.tenant_id',$1,false)", str(old))
                    assert (
                        await app.execute(
                            "UPDATE df.tenant_lake_catalogs SET status='disabled' "
                            "WHERE tenant_id=$1",
                            old,
                        )
                        == "UPDATE 1"
                    )
                    assert (
                        await app.execute(
                            "UPDATE df.tenant_lake_catalogs SET status='active' WHERE tenant_id=$1",
                            old,
                        )
                        == "UPDATE 1"
                    )
                finally:
                    await app.close()
                abandoned = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_abandon_claim($1,1)", first
                )
                assert abandoned is not None and abandoned["phase"] == "abandoned"
                next_attempt = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_claim($1,$2,'initialize')", a, ga
                )
                assert next_attempt is not None and next_attempt["attempt_no"] == 2
                # Envelope bytes change without changing version/timestamp;
                # the exact ciphertext fingerprint still invalidates CAS.
                await owner.execute(
                    "UPDATE df.sealed_secrets SET ciphertext=set_byte(ciphertext,0,"
                    "(get_byte(ciphertext,0)+1)%256) "
                    "WHERE tenant_id=$1 AND owner_kind='lake_catalog_password'",
                    a,
                )
                with pytest.raises(asyncpg.CheckViolationError, match="lake attempt changed"):
                    await owner.fetchrow(
                        "SELECT * FROM df.lake_provision_current($1,1,'claimed')",
                        next_attempt["attempt_id"],
                    )
                blocked = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_block($1,1,'metadata_changed')",
                    next_attempt["attempt_id"],
                )
                assert blocked is not None and blocked["phase"] == "blocked"
                other = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_claim($1,$2,'initialize')", b, gb
                )
                assert other is not None
                # Real forward key-epoch transition with a properly sealed
                # synthetic epoch-2 canary; stale claim cannot advance.
                canary = seal(
                    Secret(random_key()), CANARY_PLAINTEXT, platform_aad(canary_name(2), 1), 2
                )
                await owner.execute(
                    """INSERT INTO df.key_epoch_canaries(kek_id,version,wrapped_dek,
                         dek_nonce,nonce,ciphertext) VALUES(2,1,$1,$2,$3,$4)""",
                    canary.wrapped_dek,
                    canary.dek_nonce,
                    canary.nonce,
                    canary.ciphertext,
                )
                await owner.execute(
                    "UPDATE df.key_epoch_state SET phase='prepared',other_kek_id=2,generation=3"
                )
                with pytest.raises(asyncpg.CheckViolationError, match="lake attempt changed"):
                    await owner.fetchrow(
                        "SELECT * FROM df.lake_provision_current($1,1,'claimed')",
                        other["attempt_id"],
                    )
                await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_block($1,1,'metadata_changed')",
                    other["attempt_id"],
                )
            finally:
                await owner.close()
                await _drop_roles(meta, ia, ib)

        await with_db(meta, exercise)

    run(body())


def test_actual_0020_guard_nonce_and_closed_journal(request: pytest.FixtureRequest) -> None:
    """Real TLS PG guard/nonce/CAS; synthetic catalog facts, no native claim."""
    import os
    from urllib.parse import quote

    from datafoundation.config import Role, load_settings
    from datafoundation.store.lake_prepare import prepare_local_lake
    from datafoundation.store.lake_transport import connect_reserved_lake
    from tests.support.env import base_env

    meta: MetaDb = request.getfixturevalue("ns_empty_db")
    master = Secret(random_key())
    a, b, c = (uuid4() for _ in range(3))
    ia, ib = map(LakeCatalogIdentity, (a, b))
    ca = os.environ.get("DF_TEST_SYNTHETIC_LAKE_CA")
    settings = load_settings(
        base_env(
            db_url=meta.app_dsn
            + (
                "?sslmode=verify-full&sslrootcert=" + quote(ca, safe="")
                if ca
                else "?sslmode=disable"
            ),
            admin_url=meta.owner_dsn,
            DF_MASTER_KEY=master.reveal(),
            DF_TIER="2",
            DF_JOBS_EMBEDDED="false",
        ),
        Role.WORKER,
        phase=2,
    )

    async def body() -> None:
        await migrate(meta.owner_secret, "synthetic-journal")

        async def exercise(db: Database) -> None:
            await _logging_policy(meta)
            await _seed(meta, master, a, b, c)
            owner = await asyncpg.connect(meta.owner_dsn)
            pa = pb = None
            nonce_conn = None
            try:
                await owner.execute(
                    """INSERT INTO df.key_epoch_canaries(kek_id,version,wrapped_dek,
                         dek_nonce,nonce,ciphertext)
                       SELECT kek_id,version,wrapped_dek,dek_nonce,nonce,ciphertext
                       FROM df.platform_secrets WHERE name='master_key_canary'"""
                )
                await owner.execute(
                    "UPDATE df.key_epoch_state SET phase='stable',active_kek_id=1,generation=2"
                )
                for tenant in (a, b):
                    await provision_local_catalog(
                        meta.owner_secret,
                        runtime_db=db,
                        master_key=master,
                        tenant_id=tenant,
                        explicit_operator_request=True,
                    )
                ga = await owner.fetchval("SELECT df.lake_provision_record_generation($1)", a)
                gb = await owner.fetchval("SELECT df.lake_provision_record_generation($1)", b)
                aa = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_claim($1,$2,'initialize')", a, ga
                )
                ab = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_claim($1,$2,'initialize')", b, gb
                )
                assert aa is not None and ab is not None
                pa = await prepare_local_lake(
                    db, settings, a, intent="initialize", reserved_native_test=True
                )
                pb = await prepare_local_lake(
                    db, settings, b, intent="initialize", reserved_native_test=True
                )
                material_a = await pa.take()
                await pb.take()
                guard_a, guard_b = pa._guard, pb._guard
                assert guard_a is not None and guard_b is not None
                info_a = await guard_a.conn.fetchrow(
                    "SELECT pid,backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()"
                )
                info_b = await guard_b.conn.fetchrow(
                    "SELECT pid,backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()"
                )
                assert info_a is not None and info_b is not None
                args_a = (aa["attempt_id"], 1, info_a["pid"], info_a["backend_start"])
                assert await owner.fetchval(
                    "SELECT df.lake_provision_guard_valid($1,$2,$3,$4)",
                    a,
                    ga,
                    info_a["pid"],
                    info_a["backend_start"],
                ) is bool(ca)
                if not ca:
                    # Actual plaintext guard cannot start the TLS-only journal.
                    with pytest.raises(asyncpg.CheckViolationError, match="guard unavailable"):
                        await owner.fetchrow(
                            "SELECT * FROM df.lake_provision_mark_started($1,$2,$3,$4)", *args_a
                        )
                    print("actual plaintext guard refused by TLS-only journal")
                    return
                with pytest.raises(asyncpg.CheckViolationError, match="guard unavailable"):
                    await owner.fetchrow(
                        "SELECT * FROM df.lake_provision_mark_started($1,$2,$3,$4)",
                        aa["attempt_id"],
                        1,
                        info_b["pid"],
                        info_b["backend_start"],
                    )
                # Durable native-start intent and real TLS guard before any
                # synthetic external catalog mutation.
                started = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_mark_started($1,$2,$3,$4)", *args_a
                )
                assert (
                    started is not None
                    and started["phase"] == "native_started"
                    and started["revision"] == 2
                )
                started_b = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_mark_started($1,$2,$3,$4)",
                    ab["attempt_id"],
                    1,
                    info_b["pid"],
                    info_b["backend_start"],
                )
                assert started_b is not None and started_b["phase"] == "native_started"
                # Actual guard is lost before any native catalog work for B.
                await pb.aclose(native_closed=True)
                pb = None
                blocked = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_block($1,2,'guard_lost')", ab["attempt_id"]
                )
                assert blocked is not None and blocked["phase"] == "blocked"
                for mode in ("initialize", "verify_existing"):
                    with pytest.raises(asyncpg.CheckViolationError):
                        await owner.fetchrow(
                            "SELECT * FROM df.lake_provision_claim($1,$2,$3)", b, gb, mode
                        )

                # Synthetic PostgreSQL catalog table fixture, deliberately NOT
                # a DuckLake ATTACH or an initialization-complete assertion.
                # SQL journal facts/real TLS nonce are the only claims here.
                schema = '"' + ia.metadata_schema + '"'
                await guard_a.conn.execute(
                    f"CREATE TABLE {schema}.ducklake_metadata(key text,value text)"  # noqa: S608
                )
                await guard_a.conn.executemany(
                    f"INSERT INTO {schema}.ducklake_metadata VALUES($1,$2)",  # noqa: S608
                    [
                        ("version", "1.1"),
                        ("encrypted", "false"),
                        ("data_path", ia.local_data_path),
                        ("expire_older_than", "7 days"),
                        ("delete_older_than", "1 day"),
                        ("parquet_compression", "zstd"),
                    ],
                )
                from decimal import Decimal

                live_args = (
                    aa["attempt_id"],
                    2,
                    0,
                    bytes(32),
                    0,
                    0,
                    0,
                    Decimal(1),
                    Decimal(2),
                    Decimal(1),
                    Decimal(3),
                )
                live_sql = (
                    "SELECT * FROM df.lake_provision_mark_attached("
                    "$1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)"
                )
                with pytest.raises(asyncpg.CheckViolationError, match="sessions unavailable"):
                    await owner.fetchrow(live_sql, *live_args)
                nonce_conn = await connect_reserved_lake(
                    host=material_a.host,
                    hostaddr=material_a.hostaddr,
                    port=material_a.port,
                    database=material_a.database,
                    user=material_a.identity.db_role,
                    password=material_a.password,
                    sslmode=material_a.sslmode,
                    ca_pem=material_a.ca_pem,
                    application=aa["native_nonce"],
                )
                await guard_a.conn.execute(
                    f"UPDATE {schema}.ducklake_metadata SET value=$1 WHERE key=$2",  # noqa: S608
                    "1.0",
                    "version",
                )
                with pytest.raises(asyncpg.CheckViolationError, match="native witness unavailable"):
                    await owner.fetchrow(live_sql, *live_args)
                await guard_a.conn.execute(
                    f"UPDATE {schema}.ducklake_metadata SET value=$1 WHERE key=$2",  # noqa: S608
                    "1.1",
                    "version",
                )
                live = await owner.fetchrow(live_sql, *live_args)
                assert live is not None and live["phase"] == "native_attached"
                assert live["native_session_count"] == 1 and live["revision"] == 3
                # Merely claiming close cannot manufacture ready while actual
                # role nonce still connected, even with the same owner guard.
                with pytest.raises(asyncpg.CheckViolationError, match="sessions remain"):
                    await owner.fetchrow(
                        "SELECT * FROM df.lake_provision_mark_ready($1,3)", aa["attempt_id"]
                    )
                with pytest.raises(asyncpg.CheckViolationError, match="native sessions remain"):
                    await owner.execute(
                        "UPDATE df.lake_provision_attempts SET phase='ready',revision=4,"
                        "ready_at=clock_timestamp(),closed_session_count=0 WHERE attempt_id=$1",
                        aa["attempt_id"],
                    )
                await nonce_conn.close()
                assert nonce_conn.is_closed()
                nonce_conn = None
                ready = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_mark_ready($1,3)", aa["attempt_id"]
                )
                assert (
                    ready is not None
                    and ready["phase"] == "ready"
                    and ready["closed_session_count"] == 0
                )
                assert (
                    await owner.fetchval(
                        "SELECT status FROM df.tenant_lake_catalogs WHERE tenant_id=$1", a
                    )
                    == "provisioning"
                )
                with pytest.raises(
                    asyncpg.CheckViolationError, match="lake activation unavailable"
                ):
                    await owner.execute(
                        "UPDATE df.tenant_lake_catalogs SET status='active' WHERE tenant_id=$1", a
                    )
                await pa.aclose(native_closed=True)
                pa = None
                blocked_a = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_block($1,4,'operator_blocked')",
                    aa["attempt_id"],
                )
                assert blocked_a is not None and blocked_a["ready_at"] is not None
                with pytest.raises(asyncpg.CheckViolationError):
                    await owner.fetchrow(
                        "SELECT * FROM df.lake_provision_claim($1,$2,'initialize')", a, ga
                    )
                recovery = await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_claim($1,$2,'verify_existing')", a, ga
                )
                assert recovery is not None and recovery["phase"] == "claimed"
                print(
                    "journal synthetic PG fixture: real TLS guard/live nonce/zero "
                    "and blocked recovery verified"
                )
            finally:
                if nonce_conn is not None:
                    await nonce_conn.close()
                if pa is not None:
                    await pa.aclose(native_closed=True)
                if pb is not None:
                    await pb.aclose(native_closed=True)
                await owner.close()
                await _drop_roles(meta, ia, ib)

        await with_db(meta, exercise)

    run(body())
