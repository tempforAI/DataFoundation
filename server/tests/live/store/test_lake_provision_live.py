"""Actual non-super owner, tenant login/ACL and transactional rollback."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest

from datafoundation.config import Secret
from datafoundation.store import Database, Tx
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_provision import LakeProvisionError, provision_local_catalog
from datafoundation.store.sealing import Sealed, ensure_master_key_canary, seal, unseal
from tests.support.env import random_key
from tests.support.metadb import NS_OWNER, MetaCluster, MetaDb, run, with_credentials
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


async def _logging_policy(meta: MetaDb, *, allow_read: bool = True) -> None:
    # Explicit synthetic DBA precondition (not a product-side settings mutation).
    conn = await asyncpg.connect(meta.super_dsn)
    try:
        # Explicit synthetic-only DBA capability: settings flagged
        # GUC_SUPERUSER_ONLY cannot be read by an otherwise ordinary owner.
        # The product never grants this membership.
        assert meta.owner == NS_OWNER
        if allow_read:
            await conn.execute(
                f'GRANT pg_read_all_settings TO "{meta.owner}" WITH INHERIT TRUE, SET FALSE'
            )
        else:
            await conn.execute(f'REVOKE pg_read_all_settings FROM "{meta.owner}"')
        for setting, value in (
            ("log_statement", "none"),
            ("log_min_error_statement", "panic"),
            ("log_parameter_max_length", "0"),
            ("log_parameter_max_length_on_error", "0"),
            ("log_min_duration_statement", "-1"),
            ("log_min_duration_sample", "-1"),
            ("log_transaction_sample_rate", "0"),
            ("log_duration", "off"),
        ):
            assert meta.name.isalnum() or meta.name.replace("_", "").isalnum()
            await conn.execute(f"ALTER DATABASE \"{meta.name}\" SET {setting} TO '{value}'")
    finally:
        await conn.close()


async def _seed(meta: MetaDb, master: Secret, a: UUID, b: UUID, c: UUID) -> None:
    owner = await asyncpg.connect(meta.owner_dsn)
    try:
        async with owner.transaction():
            await ensure_master_key_canary(Tx(owner), master)
            await owner.execute(
                """INSERT INTO df.tenants(id,lake_enabled,status,suspended_reason) VALUES
                   ($1,true,'active',''),($2,true,'active',''),($3,true,'suspended','operator')""",
                a,
                b,
                c,
            )
    finally:
        await owner.close()


async def _counts(meta: MetaDb, identity: LakeCatalogIdentity) -> tuple[object, ...]:
    rows = await meta.owner_fetch(
        """SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=$1),
                  EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=$2),
                  (SELECT count(*) FROM df.sealed_secrets WHERE tenant_id=$3),
                  (SELECT count(*) FROM df.tenant_lake_catalogs WHERE tenant_id=$3)""",
        identity.db_role,
        identity.metadata_schema,
        identity.tenant_id,
    )
    return tuple(rows[0].values())


async def _drop_roles(meta: MetaDb, *identities: LakeCatalogIdentity) -> None:
    # Synthetic fixture cleanup, never product cleanup/production.
    conn = await asyncpg.connect(meta.super_dsn)
    try:
        for ident in identities:
            exists = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=$1)", ident.db_role
            )
            if exists:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{ident.metadata_schema}" CASCADE')
                await conn.execute(f'DROP OWNED BY "{ident.db_role}"')
                await conn.execute(f'DROP ROLE "{ident.db_role}"')
    finally:
        await conn.close()


def test_atomic_lake_provision_isolation_and_conflict(migrated_db: MetaDb) -> None:
    meta = migrated_db
    master = Secret(random_key())
    a, b, c = (uuid4() for _ in range(3))
    ia, ib, ic = map(LakeCatalogIdentity, (a, b, c))

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, a, b, c)

        async def provision(tenant: UUID, key: Secret = master) -> None:
            result = await provision_local_catalog(
                meta.owner_secret,
                runtime_db=db,
                master_key=key,
                tenant_id=tenant,
                explicit_operator_request=True,
            )
            assert result.identity.tenant_id == tenant and result.status == "provisioning"

        try:
            with pytest.raises(LakeProvisionError, match="tenant_unavailable"):
                await provision(c)
            assert await _counts(meta, ic) == (False, False, 0, 0)
            with pytest.raises(LakeProvisionError, match="key_unverified"):
                await provision(a, Secret(random_key()))
            assert await _counts(meta, ia) == (False, False, 0, 0)
            await provision(a)
            await provision(b)
            assert await _counts(meta, ia) == (True, True, 1, 1)
            assert await _counts(meta, ib) == (True, True, 1, 1)
            with pytest.raises(LakeProvisionError, match="catalog_conflict"):
                await provision(a)
            for own, foreign in ((ia, ib), (ib, ia)):
                async with db.in_tenant(own.tenant_id) as tx:
                    rows = await tx.fetch("SELECT * FROM df.tenant_lake_catalogs")
                    assert len(rows) == 1 and rows[0]["tenant_id"] == own.tenant_id
                    assert rows[0]["status"] == "provisioning"
                    assert rows[0]["provisioned_at"] is None
                    assert rows[0]["data_path"] == own.local_data_path
                    keys = await tx.fetch("SELECT * FROM df.sealed_secrets")
                    assert len(keys) == 1 and keys[0]["owner_kind"] == "lake_catalog_password"
                    row = keys[0]
                    envelope = Sealed(
                        row["kek_id"],
                        row["wrapped_dek"],
                        row["dek_nonce"],
                        row["nonce"],
                        row["ciphertext"],
                    )
                password = unseal(master, envelope, f"{own.tenant_id}|{own.tenant_id}|1".encode())
                assert len(password) == 43
                dsn = with_credentials(meta.super_dsn, own.db_role, password.decode(), meta.name)
                # Launcher must use SCRAM host auth (not trust). Verify wrong
                # password genuinely rejects before asserting valid login.
                try:
                    wrong = await asyncpg.connect(
                        with_credentials(meta.super_dsn, own.db_role, "wrong-synthetic", meta.name)
                    )
                except asyncpg.InvalidPasswordError:
                    pass
                else:
                    await wrong.close()
                    pytest.fail("fixture requires actual SCRAM host authentication")
                conn = await asyncpg.connect(dsn)
                try:
                    assert await conn.fetchval("SELECT current_user") == own.db_role
                    assert not await conn.fetchval(
                        "SELECT has_schema_privilege(current_user,'df','USAGE')"
                    )
                    await conn.execute(f'CREATE TABLE "{own.metadata_schema}".probe (id integer)')
                    await conn.execute(f'SET search_path TO "{own.metadata_schema}", pg_catalog')
                    await conn.execute("INSERT INTO probe VALUES (1)")
                    assert await conn.fetchval("SELECT count(*) FROM probe") == 1
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await conn.execute(
                            f'CREATE TABLE "{foreign.metadata_schema}".bad(id integer)'
                        )
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await conn.fetch("SELECT * FROM df.tenants")
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await conn.execute("CREATE TEMP TABLE bad(id integer)")
                finally:
                    await conn.close()
                # This explicit optional evidence path exists only for an
                # isolated launcher that owns the native PostgreSQL log.
                # It is not a deployment option or required service access.
                log_path = os.environ.get("DF_TEST_SYNTHETIC_LAKE_PG_LOG")
                if log_path:
                    super_conn = await asyncpg.connect(meta.super_dsn)
                    try:
                        verifier = await super_conn.fetchval(
                            "SELECT rolpassword FROM pg_catalog.pg_authid WHERE rolname=$1",
                            own.db_role,
                        )
                    finally:
                        await super_conn.close()
                    if not isinstance(verifier, str) or not verifier.startswith("SCRAM-SHA-256$"):
                        raise AssertionError("synthetic SCRAM verifier missing")
                    raw_log = Path(log_path).read_bytes()
                    if password in raw_log or verifier.encode() in raw_log:
                        raise AssertionError("synthetic server log leaked credential material")
                # Wrong tenant AAD cannot open the same actual envelope.
                from datafoundation.store.sealing import DecryptError

                with pytest.raises(DecryptError):
                    unseal(master, envelope, f"{foreign.tenant_id}|{foreign.tenant_id}|1".encode())
        finally:
            await _drop_roles(meta, ia, ib, ic)

    run(with_db(meta, body))


def test_catalog_rollback_and_unowned_collision(migrated_db: MetaDb) -> None:
    meta = migrated_db
    a, b, c = (uuid4() for _ in range(3))
    ia, ib, ic = map(LakeCatalogIdentity, (a, b, c))
    master = Secret(random_key())

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, a, b, c)
        conn = await asyncpg.connect(meta.owner_dsn)
        try:
            # Ordinary trigger forces a late metadata error after actual role
            # and schema DDL + sealed insert. No fixture bypass of transaction.
            await conn.execute(
                """CREATE FUNCTION df.test_lake_fail() RETURNS trigger LANGUAGE plpgsql AS $$
                   BEGIN RAISE EXCEPTION 'synthetic forced rollback'; END $$"""
            )
            await conn.execute(
                """CREATE TRIGGER test_lake_fail BEFORE INSERT ON df.tenant_lake_catalogs
                   FOR EACH ROW EXECUTE FUNCTION df.test_lake_fail()"""
            )
            with pytest.raises(LakeProvisionError, match="transaction_failed"):
                await provision_local_catalog(
                    meta.owner_secret,
                    runtime_db=db,
                    master_key=master,
                    tenant_id=a,
                    explicit_operator_request=True,
                )
            assert await _counts(meta, ia) == (False, False, 0, 0)
            await conn.execute("DROP TRIGGER test_lake_fail ON df.tenant_lake_catalogs")
            # Existing role or metadata is never adopted/overwritten.
            await conn.execute(f'CREATE ROLE "{ib.db_role}" NOLOGIN')
            with pytest.raises(LakeProvisionError, match="catalog_conflict"):
                await provision_local_catalog(
                    meta.owner_secret,
                    runtime_db=db,
                    master_key=master,
                    tenant_id=b,
                    explicit_operator_request=True,
                )
            assert await _counts(meta, ib) == (True, False, 0, 0)
            await conn.execute(
                "UPDATE df.tenants SET status='active',suspended_reason='' WHERE id=$1", c
            )
            await conn.execute(f'CREATE SCHEMA "{ic.metadata_schema}"')
            with pytest.raises(LakeProvisionError, match="catalog_conflict"):
                await provision_local_catalog(
                    meta.owner_secret,
                    runtime_db=db,
                    master_key=master,
                    tenant_id=c,
                    explicit_operator_request=True,
                )
            assert await _counts(meta, ic) == (False, True, 0, 0)

            encrypted = seal(master, b"synthetic orphan", f"{a}|{a}|1".encode())
            await conn.execute(
                """INSERT INTO df.sealed_secrets(tenant_id,owner_kind,owner_id,version,kek_id,
                   wrapped_dek,dek_nonce,nonce,ciphertext)
                   VALUES($1,'lake_catalog_password',$1,1,$2,$3,$4,$5,$6)""",
                a,
                encrypted.kek_id,
                encrypted.wrapped_dek,
                encrypted.dek_nonce,
                encrypted.nonce,
                encrypted.ciphertext,
            )
            with pytest.raises(LakeProvisionError, match="catalog_conflict"):
                await provision_local_catalog(
                    meta.owner_secret,
                    runtime_db=db,
                    master_key=master,
                    tenant_id=a,
                    explicit_operator_request=True,
                )
            assert await _counts(meta, ia) == (False, False, 1, 0)
        finally:
            await conn.close()
            await _drop_roles(meta, ia, ib, ic)

    run(with_db(meta, body))


def test_admin_identity_same_database_and_logging_gate(
    migrated_db: MetaDb, meta_cluster: MetaCluster
) -> None:
    meta = migrated_db
    master = Secret(random_key())
    a, b, c = (uuid4() for _ in range(3))
    ia = LakeCatalogIdentity(a)

    with meta_cluster.database(NS_OWNER) as foreign:

        async def body(db: Database) -> None:
            await _seed(meta, master, a, b, c)
            # Default server logging settings are not accepted for password DDL.
            with pytest.raises(LakeProvisionError, match="logging_unverified"):
                await provision_local_catalog(
                    meta.owner_secret,
                    runtime_db=db,
                    master_key=master,
                    tenant_id=a,
                    explicit_operator_request=True,
                )
            await _logging_policy(meta, allow_read=False)
            with pytest.raises(LakeProvisionError, match="logging_unverified"):
                await provision_local_catalog(
                    meta.owner_secret,
                    runtime_db=db,
                    master_key=master,
                    tenant_id=a,
                    explicit_operator_request=True,
                )
            assert await _counts(meta, ia) == (False, False, 0, 0)
            await _logging_policy(meta)
            for dsn in (Secret(meta.super_dsn), meta.app_secret, foreign.owner_secret):
                with pytest.raises(LakeProvisionError):
                    await provision_local_catalog(
                        dsn,
                        runtime_db=db,
                        master_key=master,
                        tenant_id=a,
                        explicit_operator_request=True,
                    )
            assert await _counts(meta, ia) == (False, False, 0, 0)

            # Synthetic old/foreign installation without the deployment ACL:
            # reject regardless of later role-specific grants. The component
            # must not "repair" PUBLIC itself or revoke any existing role.
            conn = await asyncpg.connect(meta.super_dsn)
            database = '"' + meta.name.replace('"', '""') + '"'
            owner = '"' + meta.owner.replace('"', '""') + '"'
            try:
                for privilege in ("CONNECT", "TEMPORARY", "CREATE"):
                    await conn.execute(f"GRANT {privilege} ON DATABASE {database} TO PUBLIC")
                    try:

                        async def public_acl() -> list[str]:
                            rows = await conn.fetch(
                                """SELECT x.privilege_type FROM pg_catalog.pg_database d,
                                     LATERAL pg_catalog.aclexplode(d.datacl) AS x
                                   WHERE d.datname=$1 AND x.grantee=0 ORDER BY x.privilege_type""",
                                meta.name,
                            )
                            return [row["privilege_type"] for row in rows]

                        before_acl = await public_acl()
                        expected = (
                            {"TEMP", "TEMPORARY"} if privilege == "TEMPORARY" else {privilege}
                        )
                        assert len(before_acl) == 1 and before_acl[0] in expected
                        with pytest.raises(LakeProvisionError, match="isolation_unverified"):
                            await provision_local_catalog(
                                meta.owner_secret,
                                runtime_db=db,
                                master_key=master,
                                tenant_id=a,
                                explicit_operator_request=True,
                            )
                        assert await public_acl() == before_acl
                        assert await _counts(meta, ia) == (False, False, 0, 0)
                    finally:
                        await conn.execute(f"REVOKE {privilege} ON DATABASE {database} FROM PUBLIC")

                # An actual event trigger is a reason to refuse, not to
                # disable or bypass it. Synthetic DBA creates/removes it;
                # the component must leave its state unchanged.
                await conn.execute(
                    """CREATE FUNCTION df.test_lake_event() RETURNS event_trigger
                       LANGUAGE plpgsql AS $$ BEGIN
                         RAISE EXCEPTION 'synthetic event trigger';
                       END $$"""
                )
                await conn.execute(
                    """CREATE EVENT TRIGGER test_lake_event ON ddl_command_start
                       EXECUTE FUNCTION df.test_lake_event()"""
                )
                try:
                    with pytest.raises(LakeProvisionError, match="logging_unverified"):
                        await provision_local_catalog(
                            meta.owner_secret,
                            runtime_db=db,
                            master_key=master,
                            tenant_id=a,
                            explicit_operator_request=True,
                        )
                    assert await conn.fetchval(
                        "SELECT evtenabled='O' FROM pg_catalog.pg_event_trigger "
                        "WHERE evtname='test_lake_event'"
                    )
                    assert await _counts(meta, ia) == (False, False, 0, 0)
                finally:
                    # Fixture-only cleanup of its own synthetic trigger.
                    await conn.execute("DROP EVENT TRIGGER test_lake_event")
                    await conn.execute("DROP FUNCTION df.test_lake_event()")

                # Ownership alone does not prove effective TEMP (needed by
                # pg_temp helper) or CREATE (needed for schema authorization).
                for privilege in ("TEMPORARY", "CREATE"):
                    await conn.execute(f"REVOKE {privilege} ON DATABASE {database} FROM {owner}")
                    try:
                        assert not await conn.fetchval(
                            "SELECT pg_catalog.has_database_privilege($1,$2,$3)",
                            meta.owner,
                            meta.name,
                            privilege,
                        )
                        with pytest.raises(LakeProvisionError, match="admin_untrusted"):
                            await provision_local_catalog(
                                meta.owner_secret,
                                runtime_db=db,
                                master_key=master,
                                tenant_id=a,
                                explicit_operator_request=True,
                            )
                        assert await _counts(meta, ia) == (False, False, 0, 0)
                    finally:
                        await conn.execute(f"GRANT {privilege} ON DATABASE {database} TO {owner}")
            finally:
                await conn.close()

        run(with_db(meta, body))
