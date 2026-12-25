"""Real TLS PG16 stable epoch and held guard; not actual journal native readiness."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import asyncpg
import pytest

from datafoundation.config import Role, Secret, load_settings
from datafoundation.engine import lake_mount
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from datafoundation.engine.lake_path import open_verified_lake_paths
from datafoundation.store import Database
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_journal_evidence import (
    ClaimedInitialization,
    CommittedNativeStart,
    JournalPhysical,
)
from datafoundation.store.lake_prepare import (
    LakePreparationError,
    PreparedLakeCatalog,
    prepare_local_lake,
)
from datafoundation.store.lake_provision import provision_local_catalog
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy, _seed
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_actual_journal_claim_guard_epoch_and_fixed_path_refusal(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """Actual owner SQL claim/start, never fake path witnesses or ready."""
    meta: MetaDb = request.getfixturevalue("migrated_db")
    ca_path = os.environ.get("DF_TEST_SYNTHETIC_LAKE_CA")
    master = Secret(random_key())
    a, b, c = (uuid4() for _ in range(3))
    ia = LakeCatalogIdentity(a)
    settings = load_settings(
        base_env(
            db_url=meta.app_dsn
            + (
                "?sslmode=verify-full&sslrootcert=" + quote(ca_path, safe="")
                if ca_path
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

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, a, b, c)
        owner = await asyncpg.connect(meta.owner_dsn)
        prepared: PreparedLakeCatalog | None = None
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
            await provision_local_catalog(
                meta.owner_secret,
                runtime_db=db,
                master_key=master,
                tenant_id=a,
                explicit_operator_request=True,
            )
            generation = await owner.fetchval("SELECT df.lake_provision_record_generation($1)", a)
            physical = await owner.fetchrow(
                "SELECT system_identifier,database_oid,role_oid,schema_oid "
                "FROM df.lake_provision_generations WHERE tenant_id=$1 AND generation=$2",
                a,
                generation,
            )
            row = await owner.fetchrow(
                "SELECT * FROM df.lake_provision_claim($1,$2,'initialize')", a, generation
            )
            assert physical and row and row["phase"] == "claimed"
            claim = ClaimedInitialization(
                a,
                generation,
                row["attempt_id"],
                row["native_nonce"],
                JournalPhysical(*physical.values()),
                row["key_epoch_generation"],
                row["credential_id"],
                row["credential_version"],
                row["credential_updated_at"],
                row["credential_kek_id"],
                bytes(row["credential_fingerprint"]),
                row["tenant_updated_at"],
                row["catalog_updated_at"],
                row["revision"],
            )
            if not ca_path:
                # Actual plain metadata fixture: prove the TLS-only journal
                # rejects before consuming material or acquiring native guard.
                prepared = await prepare_local_lake(
                    db, settings, a, intent="initialize", reserved_native_test=True
                )
                with pytest.raises(LakePreparationError, match="invalid_request"):
                    await prepared._bind_journal_claim(claim)
                assert prepared._guard is None
                return
            bad = await prepare_local_lake(
                db, settings, a, intent="initialize", reserved_native_test=True
            )
            try:
                with pytest.raises(LakePreparationError, match="credential_invalid"):
                    await bad._bind_journal_claim(
                        replace(claim, key_epoch_generation=claim.key_epoch_generation + 1)
                    )
                assert bad._guard is None
                with pytest.raises(LakePreparationError):
                    await bad.take()
            finally:
                await bad.aclose(native_closed=True)
            prepared = await prepare_local_lake(
                db, settings, a, intent="initialize", reserved_native_test=True
            )
            await prepared._bind_journal_claim(claim)
            material = await prepared.take()
            witness = await prepared._journal_guard_witness()
            assert (
                await owner.fetchval(
                    "SELECT df.lake_provision_guard_valid($1,$2,$3,$4)",
                    a,
                    generation,
                    witness.pid,
                    witness.backend_started_at,
                )
                is True
            )
            assert witness.physical == claim.physical
            started_row = await owner.fetchrow(
                "SELECT * FROM df.lake_provision_mark_started($1,$2,$3,$4)",
                claim.attempt_id,
                claim.revision,
                witness.pid,
                witness.backend_started_at,
            )
            assert started_row and started_row["phase"] == "native_started"
            started = CommittedNativeStart(claim, witness, started_row["revision"])
            # True isolated owned temp directories are deliberately not the
            # journal's fixed /data path. Do not fabricate metadata or mount.
            for area in ("lake", "files"):
                (tmp_path / area / str(a)).mkdir(parents=True, mode=0o700)
            spec = SnapshotSpec(
                tmp_path,
                tmp_path,
                a,
                role="worker",
                job_id=uuid4(),
                preload=("postgres", "ducklake"),
            )
            assert material.ca_pem is not None
            ca = lake_mount._PrivateCA.create(material.ca_pem)
            try:
                with open_verified_lake_paths(tmp_path, ia, "worker") as dirs:
                    with pytest.raises(EngineUnavailable):
                        await lake_mount._journal_native_binding(
                            spec, prepared, material, dirs, ca, started
                        )
                with pytest.raises(EngineUnavailable):
                    await lake_mount.initialize_reserved_local_lake(spec, prepared)
            finally:
                ca.close()
            assert (
                await owner.fetchval(
                    "SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE application_name=$1",
                    claim.nonce,
                )
                == 0
            )
            assert (
                await owner.fetchval(
                    "SELECT df.lake_provision_schema_empty($1)", physical["schema_oid"]
                )
                is True
            )
            assert (
                await owner.fetchval(
                    "SELECT status FROM df.tenant_lake_catalogs WHERE tenant_id=$1", a
                )
                == "provisioning"
            )
            # Actual held guard lost on isolated synthetic backend only.
            control = await asyncpg.connect(meta.super_dsn)
            try:
                assert await control.fetchval("SELECT pg_terminate_backend($1)", witness.pid)
            finally:
                await control.close()
            with pytest.raises(LakePreparationError, match="guard_lost"):
                await prepared._journal_guard_witness()
            assert (
                await owner.fetchval(
                    "SELECT df.lake_provision_guard_valid($1,$2,$3,$4)",
                    a,
                    generation,
                    witness.pid,
                    witness.backend_started_at,
                )
                is False
            )
            await prepared.aclose(native_closed=True)  # no native ever launched
            prepared = None
            blocked = await owner.fetchrow(
                "SELECT * FROM df.lake_provision_block($1,2,'guard_lost')", claim.attempt_id
            )
            assert blocked and blocked["phase"] == "blocked"
            with pytest.raises(asyncpg.CheckViolationError):
                await owner.fetchrow(
                    "SELECT * FROM df.lake_provision_claim($1,$2,'initialize')", a, generation
                )
        finally:
            if prepared is not None:
                await prepared.aclose(native_closed=True)
            await owner.close()
            await _drop_roles(meta, ia)

    run(with_db(meta, body))
