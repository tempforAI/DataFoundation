"""Real synthetic PG inventory across active/suspended RLS tenants.

This is a source-only fixture pending the principal's next test window. It seeds
synthetic legacy envelopes, never invokes production key-rotation or jobs.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from uuid import UUID, uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.connect.credentials import credential_aad
from datafoundation.connect.master_sync.material import IdentityBinding, _aad
from datafoundation.store import Database
from datafoundation.store.key_epoch_inventory import observe_legacy_key_inventory
from datafoundation.store.sealing import CANARY_NAME, CANARY_PLAINTEXT, platform_aad, seal
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db


def _new_secret() -> Secret:
    return Secret(base64.b64encode(secrets.token_bytes(32)).decode())


@pytest.mark.live
@pytest.mark.security
def test_real_rls_inventory_canary_mixed_epoch_and_no_write(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        old, new = _new_secret(), _new_secret()
        a, b, owner, mapping, dataset = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()

        async def seed_platform(name: str, key: Secret, value: bytes) -> None:
            wrapped = seal(key, value, platform_aad(name, 1))
            async with db.platform() as tx:
                await tx.execute(
                    """INSERT INTO df.platform_secrets(name,version,kek_id,wrapped_dek,dek_nonce,
                          nonce,ciphertext) VALUES($1,1,$2,$3,$4,$5,$6)""",
                    name,
                    wrapped.kek_id,
                    wrapped.wrapped_dek,
                    wrapped.dek_nonce,
                    wrapped.nonce,
                    wrapped.ciphertext,
                )

        async def seed_tenant(tenant: UUID, kind: str, key: Secret) -> None:
            record = tenant if kind == "lake_catalog_password" else uuid4()
            wrapped = seal(key, b"synthetic credential payload", credential_aad(tenant, record, 1))
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.sealed_secrets(tenant_id,owner_kind,owner_id,version,kek_id,
                          wrapped_dek,dek_nonce,nonce,ciphertext)
                       VALUES($1,$2,$3,1,$4,$5,$6,$7,$8)""",
                    tenant,
                    kind,
                    record,
                    wrapped.kek_id,
                    wrapped.wrapped_dek,
                    wrapped.dek_nonce,
                    wrapped.nonce,
                    wrapped.ciphertext,
                )

        async def digest() -> bytes:
            # Test-only owner read of metadata ciphertext for a before/after
            # equality proof. The digest alone is compared; no payload or
            # envelope bytes appear in assertion output or inventory report.
            h = hashlib.sha256()
            for query in (
                "SELECT * FROM df.platform_secrets ORDER BY name",
                "SELECT * FROM df.sealed_secrets ORDER BY tenant_id,id",
                "SELECT * FROM df.master_sync_state ORDER BY tenant_id,master_sync_id,"
                "identity_digest",
                "SELECT id,status,suspended_reason FROM df.tenants ORDER BY id",
                "SELECT * FROM df.df_jobs ORDER BY id",
            ):
                h.update(repr(await migrated_db.owner_fetch(query)).encode())
            return h.digest()

        for tenant in (a, b):
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "INSERT INTO df.tenants(id,status,suspended_reason) VALUES($1,$2,$3)",
                    tenant,
                    "active" if tenant == a else "suspended",
                    "" if tenant == a else "operator",
                )
        await seed_platform(CANARY_NAME, old, CANARY_PLAINTEXT)
        await seed_platform("zens_client_secret", old, b"synthetic pairing credential")
        await seed_tenant(a, "source_credential", old)
        await seed_tenant(a, "action_params", old)
        await seed_tenant(b, "lake_catalog_password", old)
        async with db.in_tenant(b) as tx:
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                   VALUES($1,$2,'raw','synthetic','lake','ducklake','upload',$3)""",
                dataset,
                b,
                owner,
            )
            await tx.execute(
                """INSERT INTO df.master_syncs(id,tenant_id,key,name,source_dataset_id,object_type,
                       identity,fields,schedule,owner_id)
                   VALUES($1,$2,'synthetic','Synthetic inventory',$3,'equipment',
                          '{"mode":"identity","parts":[{"property":"code","column":"code"}]}',
                          '[]','{"type":"manual"}',$4)""",
                mapping,
                b,
                dataset,
                owner,
            )
            binding = IdentityBinding(
                b,
                mapping,
                dataset,
                hashlib.sha256(b"config").digest(),
                hashlib.sha256(b"identity").digest(),
                uuid4(),
                uuid4(),
            )
            wrapped = seal(old, b'{"code":"synthetic"}', _aad(binding))
            await tx.execute(
                """INSERT INTO df.master_sync_state(tenant_id,master_sync_id,identity_digest,
                       payload_digest,identity_material_version,identity_material_source_dataset_id,
                       identity_material_config_digest,identity_material_run_id,
                       identity_material_job_id,identity_material_kek_id,
                       identity_material_wrapped_dek,identity_material_dek_nonce,
                       identity_material_nonce,identity_material_ciphertext)
                   VALUES($1,$2,$3,$4,1,$5,$6,$7,$8,$9,$10,$11,$12,$13)""",
                b,
                mapping,
                binding.identity_digest,
                bytes(32),
                dataset,
                binding.config_digest,
                binding.run_id,
                binding.job_id,
                wrapped.kek_id,
                wrapped.wrapped_dek,
                wrapped.dek_nonce,
                wrapped.nonce,
                wrapped.ciphertext,
            )
            # A digest-only pre-0012 legacy row is not an envelope.
            await tx.execute(
                """INSERT INTO df.master_sync_state(tenant_id,master_sync_id,identity_digest,
                       payload_digest) VALUES($1,$2,$3,$4)""",
                b,
                mapping,
                bytes(32),
                bytes(32),
            )

        before = await digest()
        report = await observe_legacy_key_inventory(db, old)
        assert report["canary_key_match"] == "current"
        assert report["legacy_canary_epoch"] == 1
        assert report["by_epoch"] == {1: 6}
        assert report["by_wrap_match"] == {"current": 6}
        assert report["tenants_touched"] == 2
        assert report["observed_single_legacy_key"] is True
        assert report["rotation_verified"] is report["global_snapshot"] is False
        assert await digest() == before

        # Reproduce the actual legacy hazard: old process canary still epoch 1,
        # another writer used new key with DEFAULT_ID=1. No amount of counting
        # by epoch alone can detect this.
        await seed_tenant(b, "source_credential", new)
        before = await digest()
        mixed = await observe_legacy_key_inventory(db, new, old)
        assert mixed["canary_key_match"] == "previous"
        assert mixed["by_epoch"] == {1: 7}
        assert mixed["by_wrap_match"] == {"current": 1, "previous": 6}
        assert mixed["observed_single_legacy_key"] is False
        assert mixed["rotation_verified"] is False
        assert await digest() == before

        # Missing previous configuration cannot be considered safe merely
        # because a newly written envelope authenticated.
        only_new = await observe_legacy_key_inventory(db, new)
        assert only_new["canary_key_match"] == "neither"
        assert only_new["by_wrap_match"] == {"current": 1, "neither": 6}
        assert await digest() == before

    run(with_db(migrated_db, body))
