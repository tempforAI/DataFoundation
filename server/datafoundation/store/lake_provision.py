"""Unregistered, default-off local catalog provisioning (05 §13.2, 08 §4.2).

Only a trusted offline operator may supply the admin connection and explicit
request. No runtime/CLI import, native attach, filesystem IO or active state.
External logging/audit controls still require deployment-level verification.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

import asyncpg

from datafoundation.config import Secret
from datafoundation.store.db import Database, Tx
from datafoundation.store.errors import StoreError
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.sealing import CURRENT_KEK_ID, ensure_master_key_canary, seal
from datafoundation.store.selfcheck import (
    _confirm_same_database,
    check_admin_connection,
    check_role,
)

Failure = Literal[
    "disabled",
    "invalid_request",
    "admin_untrusted",
    "logging_unverified",
    "tenant_unavailable",
    "catalog_conflict",
    "isolation_unverified",
    "key_unverified",
    "transaction_failed",
]


class LakeProvisionError(Exception):
    def __init__(self, code: Failure) -> None:
        self.code = code
        super().__init__("lake_provision_" + code)


@dataclass(frozen=True)
class LakeProvisionResult:
    identity: LakeCatalogIdentity = field(repr=False)
    status: Literal["provisioning"] = "provisioning"


def _identifier(value: str) -> str:
    # Only used on fixed UUID-derived names and the independently verified live
    # database identifier. PostgreSQL identifier quoting, not SQL parameters.
    if not value or "\x00" in value or len(value.encode()) > 63:
        raise LakeProvisionError("admin_untrusted")
    return '"' + value.replace('"', '""') + '"'


def _scram_verifier(password: bytes) -> str:
    """RFC 5802 SCRAM-SHA-256 verifier; primitives from the stdlib.

    The generated password is ASCII base64url, so SASLprep has no effect.
    PostgreSQL accepts the standard SCRAM verifier without receiving the
    original plaintext password. The verifier itself remains confidential.
    """
    salt = secrets.token_bytes(16)
    iterations = 4096
    salted = hashlib.pbkdf2_hmac("sha256", password, salt, iterations)
    stored = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server = hmac.digest(salted, b"Server Key", "sha256")

    def encode(raw: bytes) -> str:
        return base64.b64encode(raw).decode("ascii")

    return f"SCRAM-SHA-256${iterations}:{encode(salt)}${encode(stored)}:{encode(server)}"


async def _trusted_admin(tx: Tx, db: Database) -> str:
    # Identity and both halves of the lock challenge must use the actual
    # bounded, transaction-local catalog search path, not role/database defaults.
    await check_admin_connection(tx)
    async with db.platform() as app:
        await app.execute("SET LOCAL search_path=pg_catalog")
        await check_role(app)
        if await app.fetchval("SELECT current_user='df_app' AND session_user='df_app'") is not True:
            raise LakeProvisionError("admin_untrusted")
        await _confirm_same_database(app, tx)
    row = await tx.fetchrow(
        """SELECT d.datname, u.rolsuper, u.rolcreaterole, u.rolcreatedb,
                  u.rolbypassrls, u.rolreplication, u.rolcanlogin,
                  u.oid=d.datdba AS owns_db, current_user=session_user AS direct_login,
                  pg_catalog.pg_has_role(u.rolname,'df_app','SET') AS app_set,
                  pg_catalog.has_database_privilege(u.oid,d.oid,'CREATE') AS admin_create,
                  pg_catalog.has_database_privilege(u.oid,d.oid,'TEMP') AS admin_temp,
                  NOT EXISTS(
                    SELECT 1 FROM pg_catalog.aclexplode(
                      COALESCE(d.datacl,pg_catalog.acldefault('d',d.datdba))) AS a
                    WHERE a.grantee=0
                      AND a.privilege_type IN ('CONNECT','TEMP','TEMPORARY','CREATE')
                  ) AS public_closed,
                  EXISTS(SELECT 1 FROM df.df_schema_migrations) AS migrated,
                  (SELECT nspowner=u.oid FROM pg_catalog.pg_namespace WHERE nspname='df') AS owns_df
           FROM pg_catalog.pg_database d JOIN pg_catalog.pg_roles u ON u.rolname=current_user
           WHERE d.datname=pg_catalog.current_database()"""
    )
    if (
        row is None
        or row["rolsuper"] is not False
        or row["rolcreaterole"] is not True
        or row["rolcreatedb"] is not False
        or row["rolbypassrls"] is not False
        or row["rolreplication"] is not False
        or row["rolcanlogin"] is not True
        or row["owns_db"] is not True
        or row["direct_login"] is not True
        or row["app_set"] is not True
        or row["admin_create"] is not True
        or row["admin_temp"] is not True
        or row["migrated"] is not True
        or row["owns_df"] is not True
        or not isinstance(row["datname"], str)
    ):
        raise LakeProvisionError("admin_untrusted")
    if row["public_closed"] is not True:
        raise LakeProvisionError("isolation_unverified")
    return row["datname"]


async def _safe_logging(tx: Tx) -> None:
    # Do not elevate permissions or alter DB logging settings. A product cannot
    # prove arbitrary external audit collectors; this reserved primitive rejects
    # non-conforming server settings and remains independently gated.
    try:
        safe = await tx.fetchval(
            """SELECT pg_catalog.current_setting('log_statement')='none'
                 AND pg_catalog.current_setting('log_min_error_statement')='panic'
                 AND pg_catalog.current_setting('log_parameter_max_length')='0'
                 AND pg_catalog.current_setting('log_parameter_max_length_on_error')='0'
                 AND pg_catalog.current_setting('log_min_duration_statement')='-1'
                 AND pg_catalog.current_setting('log_min_duration_sample')='-1'
                 AND pg_catalog.current_setting('log_transaction_sample_rate')='0'
                 AND pg_catalog.current_setting('log_duration')='off'
                 AND pg_catalog.current_setting('debug_print_parse')='off'
                 AND pg_catalog.current_setting('debug_print_rewritten')='off'
                 AND pg_catalog.current_setting('debug_print_plan')='off'
                 AND pg_catalog.current_setting('log_parser_stats')='off'
                 AND pg_catalog.current_setting('log_planner_stats')='off'
                 AND pg_catalog.current_setting('log_executor_stats')='off'
                 AND pg_catalog.current_setting('log_statement_stats')='off'
                 AND pg_catalog.current_setting('log_min_messages')
                     IN ('warning','error','log','fatal','panic')
                 AND pg_catalog.current_setting('shared_preload_libraries')=''
                 AND pg_catalog.current_setting('session_preload_libraries')=''
                 AND pg_catalog.current_setting('local_preload_libraries')=''
                 AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_event_trigger WHERE evtenabled<>'D')"""
        )
    except StoreError:
        # Restricted GUC visibility is not evidence of safe settings.
        raise LakeProvisionError("logging_unverified") from None
    if safe is not True:
        raise LakeProvisionError("logging_unverified")


async def _provision(
    tx: Tx, db: Database, master: Secret, identity: LakeCatalogIdentity
) -> LakeProvisionResult:
    # No indefinite queue for a privileged operation. All locks and DDL are
    # owned by this transaction; the tenant row serializes lifecycle changes.
    await tx.execute("SET LOCAL lock_timeout='2s'")
    await tx.execute("SET LOCAL statement_timeout='5s'")
    await tx.execute("SET LOCAL search_path=pg_catalog")
    database = await _trusted_admin(tx, db)
    await _safe_logging(tx)
    await tx.execute(
        "SELECT pg_catalog.pg_advisory_xact_lock(df.advisory_key($1))",
        "df_lake_provision:" + identity.tenant_id.hex,
    )
    tenant = await tx.fetchrow(
        "SELECT status,lake_enabled FROM df.tenants WHERE id=$1 FOR UPDATE",
        identity.tenant_id,
    )
    if tenant is None or tenant["status"] != "active" or tenant["lake_enabled"] is not True:
        raise LakeProvisionError("tenant_unavailable")
    # The existing owner intentionally accesses tenant rows as documented in
    # 05 §1.5; every metadata read/write is explicitly bound to this tenant.
    conflict = await tx.fetchval(
        """SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=$1)
             OR EXISTS(SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname=$2)
             OR EXISTS(SELECT 1 FROM df.tenant_lake_catalogs
                       WHERE tenant_id=$3 OR db_role=$1 OR metadata_schema=$2)
             OR EXISTS(SELECT 1 FROM df.sealed_secrets
                       WHERE owner_kind='lake_catalog_password'
                         AND (tenant_id=$3 OR owner_id=$3))""",
        identity.db_role,
        identity.metadata_schema,
        identity.tenant_id,
    )
    if conflict is not False:
        raise LakeProvisionError("catalog_conflict")
    canary_epoch = await tx.fetchval(
        "SELECT kek_id FROM df.platform_secrets WHERE name='master_key_canary' FOR SHARE"
    )
    if canary_epoch != CURRENT_KEK_ID or CURRENT_KEK_ID != 1:
        raise LakeProvisionError("key_unverified")
    try:
        await ensure_master_key_canary(tx, master, create_missing=False)
    except Exception:
        raise LakeProvisionError("key_unverified") from None

    role = _identifier(identity.db_role)
    schema = _identifier(identity.metadata_schema)
    # Generate 32 bytes entropy. Only verifier reaches PG; only the envelope
    # reaches metadata. No raw credentials in return, DSN, exception or logs.
    password = secrets.token_urlsafe(32).encode("ascii")
    encrypted = seal(master, password, f"{identity.tenant_id}|{identity.tenant_id}|1".encode())
    verifier = _scram_verifier(password)
    await tx.execute(
        f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
        "NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 20"
    )
    await tx.execute(f"GRANT {role} TO CURRENT_USER WITH INHERIT TRUE, SET TRUE")
    await tx.execute(f"CREATE SCHEMA {schema} AUTHORIZATION {role}")
    await tx.execute(f"REVOKE ALL ON SCHEMA {schema} FROM PUBLIC")
    await tx.execute(f"GRANT CONNECT ON DATABASE {_identifier(database)} TO {role}")

    # No inherited membership and no privileges on any other application
    # schema. System catalog visibility is PostgreSQL's ordinary metadata
    # behavior, not access to another tenant's relations.
    valid = await tx.fetchval(
        """SELECT r.rolcanlogin AND NOT r.rolsuper AND NOT r.rolcreatedb
             AND NOT r.rolcreaterole AND NOT r.rolreplication AND NOT r.rolbypassrls
             AND NOT r.rolinherit AND r.rolconnlimit=20 AND n.nspowner=r.oid
             AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid)
             AND EXISTS(SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.roleid=r.oid
               AND m.member=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname=current_user)
               AND m.inherit_option AND m.set_option)
             AND pg_catalog.has_database_privilege(r.oid,pg_catalog.current_database(),'CONNECT')
             AND NOT pg_catalog.has_database_privilege(r.oid,pg_catalog.current_database(),'CREATE')
             AND NOT pg_catalog.has_database_privilege(r.oid,pg_catalog.current_database(),'TEMP')
             AND NOT EXISTS(
               SELECT 1 FROM pg_catalog.pg_namespace x WHERE x.oid<>n.oid
                 AND x.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
                 AND x.nspname NOT LIKE 'pg_temp_%' AND x.nspname NOT LIKE 'pg_toast_temp_%'
                 AND (pg_catalog.has_schema_privilege(r.oid,x.oid,'USAGE')
                      OR pg_catalog.has_schema_privilege(r.oid,x.oid,'CREATE')))
           FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_namespace n
           WHERE r.rolname=$1 AND n.nspname=$2""",
        identity.db_role,
        identity.metadata_schema,
    )
    if valid is not True:
        raise LakeProvisionError("isolation_unverified")

    await tx.execute(
        """INSERT INTO df.sealed_secrets
          (tenant_id,owner_kind,owner_id,version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext)
          VALUES ($1,'lake_catalog_password',$1,1,$2,$3,$4,$5,$6)""",
        identity.tenant_id,
        encrypted.kek_id,
        encrypted.wrapped_dek,
        encrypted.dek_nonce,
        encrypted.nonce,
        encrypted.ciphertext,
    )
    await tx.execute(
        """INSERT INTO df.tenant_lake_catalogs
          (tenant_id,metadata_schema,db_role,data_path,storage,encrypted,status)
          VALUES ($1,$2,$3,$4,'local',false,'provisioning')""",
        identity.tenant_id,
        identity.metadata_schema,
        identity.db_role,
        identity.local_data_path,
    )
    # Utility syntax cannot accept a protocol bind parameter. This constant,
    # session-local SECURITY INVOKER function takes bound parameters and is
    # dropped in the same transaction. Its dynamic utility is identifier/literal
    # quoted; neither password nor verifier appears in client SQL text.
    await tx.execute(
        r"""CREATE FUNCTION pg_temp.df_set_lake_password(target text, verifier text)
           RETURNS void LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog AS $$
           BEGIN
             IF target !~ '^df_lake_[0-9a-f]{32}$'
                OR verifier !~ ('^SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]+\$'
                                  || '[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+$')
             THEN RAISE EXCEPTION 'lake_password_invalid'; END IF;
             EXECUTE pg_catalog.format('ALTER ROLE %I PASSWORD %L',target,verifier);
           EXCEPTION WHEN OTHERS THEN
             RAISE EXCEPTION 'lake_password_failed';
           END $$"""
    )
    owned_helper = await tx.fetchval(
        """SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_proc p
             JOIN pg_catalog.pg_roles r ON r.oid=p.proowner
             WHERE p.pronamespace=pg_catalog.pg_my_temp_schema()
               AND p.proname='df_set_lake_password' AND r.rolname=current_user
               AND NOT p.prosecdef AND p.pronargs=2
               AND p.proargtypes='25 25'::pg_catalog.oidvector
               AND p.prorettype='pg_catalog.void'::pg_catalog.regtype
               AND p.proconfig=ARRAY['search_path=pg_catalog'])"""
    )
    if owned_helper is not True:
        raise LakeProvisionError("admin_untrusted")
    await tx.execute("SELECT pg_temp.df_set_lake_password($1,$2)", identity.db_role, verifier)
    await tx.execute("DROP FUNCTION pg_temp.df_set_lake_password(text,text)")
    return LakeProvisionResult(identity)


async def provision_local_catalog(
    admin_dsn: Secret,
    *,
    runtime_db: Database,
    master_key: Secret,
    tenant_id: UUID,
    explicit_operator_request: bool = False,
) -> LakeProvisionResult:
    if explicit_operator_request is not True:
        raise LakeProvisionError("disabled")
    if not isinstance(tenant_id, UUID) or runtime_db is None:
        raise LakeProvisionError("invalid_request")
    identity = LakeCatalogIdentity(tenant_id)
    conn: asyncpg.Connection | None = None
    try:
        conn = await asyncpg.connect(
            admin_dsn.reveal(),
            timeout=5,
            command_timeout=8,
            server_settings={"application_name": "df-lake-provision"},
        )
        async with conn.transaction():
            return await _provision(Tx(conn), runtime_db, master_key, identity)
    except LakeProvisionError:
        raise
    except Exception:
        # In particular never propagate asyncpg's utility SQL, DSN, verifier,
        # fault-detail values or a chained exception with them.
        raise LakeProvisionError("transaction_failed") from None
    finally:
        if conn is not None:
            try:
                await conn.close(timeout=2)
            except Exception:
                conn.terminate()
