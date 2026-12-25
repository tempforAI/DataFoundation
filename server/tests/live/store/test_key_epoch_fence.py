"""Forward migration and epoch-fence controls on a synthetic non-superuser DB.

The explicit owner transitions here are fixture operations, not a production
rotation CLI or proof that any deployed node has actually drained.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import asyncpg
import pytest

from datafoundation.config import Secret
from datafoundation.connect.credentials import credential_aad
from datafoundation.connect.master_sync.material import IdentityBinding, _aad
from datafoundation.store import Database
from datafoundation.store.errors import CheckViolation, InsufficientPrivilege
from datafoundation.store.key_epoch import EpochCanary, EpochState, canary_name, resolve_keyring
from datafoundation.store.migrate import load_migrations, migrate
from datafoundation.store.sealing import CANARY_NAME, CANARY_PLAINTEXT, Sealed, platform_aad, seal
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db


@dataclass(frozen=True)
class Seed:
    old: Secret = field(repr=False)
    new: Secret = field(repr=False)
    a: UUID
    b: UUID
    source: UUID
    binding: IdentityBinding = field(repr=False)
    platform_canary: Sealed = field(repr=False)
    platform_pair: Sealed = field(repr=False)
    tenant: Sealed = field(repr=False)
    identity: Sealed = field(repr=False)


def _random_key() -> Secret:
    return Secret(base64.b64encode(secrets.token_bytes(32)).decode("ascii"))


async def _seed(db: Database) -> Seed:
    old, new = _random_key(), _random_key()
    a, b, source, mapping, dataset, owner = (uuid4() for _ in range(6))
    binding = IdentityBinding(
        b,
        mapping,
        dataset,
        hashlib.sha256(b"config").digest(),
        hashlib.sha256(b"identity").digest(),
        uuid4(),
        uuid4(),
    )
    canary = seal(old, CANARY_PLAINTEXT, platform_aad(CANARY_NAME, 1), 1)
    pair = seal(old, b"synthetic pairing", platform_aad("zens_client_secret", 1), 1)
    tenant = seal(old, b"synthetic credential", credential_aad(a, source, 1), 1)
    identity = seal(old, b'{"code":"fixture"}', _aad(binding), 1)
    async with db.platform() as tx:
        for name, value in ((CANARY_NAME, canary), ("zens_client_secret", pair)):
            await tx.execute(
                """INSERT INTO df.platform_secrets(name,version,kek_id,wrapped_dek,
                 dek_nonce,nonce,ciphertext) VALUES($1,1,$2,$3,$4,$5,$6)""",
                name,
                value.kek_id,
                value.wrapped_dek,
                value.dek_nonce,
                value.nonce,
                value.ciphertext,
            )
    for tenant_id, status, reason in ((a, "active", ""), (b, "suspended", "operator")):
        async with db.in_tenant(tenant_id) as tx:
            await tx.execute(
                "INSERT INTO df.tenants(id,status,suspended_reason) VALUES($1,$2,$3)",
                tenant_id,
                status,
                reason,
            )
    async with db.in_tenant(a) as tx:
        await tx.execute(
            """INSERT INTO df.sealed_secrets(tenant_id,owner_kind,owner_id,
                        version,kek_id,
                      wrapped_dek,dek_nonce,nonce,ciphertext)
                      VALUES($1,'source_credential',$2,1,$3,$4,$5,$6,$7)""",
            a,
            source,
            tenant.kek_id,
            tenant.wrapped_dek,
            tenant.dek_nonce,
            tenant.nonce,
            tenant.ciphertext,
        )
    async with db.in_tenant(b) as tx:
        await tx.execute(
            """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                   VALUES($1,$2,'raw','fixture','lake','ducklake','upload',$3)""",
            dataset,
            b,
            owner,
        )
        await tx.execute(
            """INSERT INTO df.master_syncs(id,tenant_id,key,name,source_dataset_id,object_type,
                       identity,fields,schedule,owner_id)
                   VALUES($1,$2,'fixture','Synthetic epoch',$3,'equipment',
                          '{"mode":"identity","parts":[{"property":"code","column":"code"}]}',
                          '[]','{"type":"manual"}',$4)""",
            mapping,
            b,
            dataset,
            owner,
        )
        await tx.execute(
            """INSERT INTO df.master_sync_state(tenant_id,master_sync_id,identity_digest,
                       payload_digest,identity_material_version,identity_material_source_dataset_id,
                       identity_material_config_digest,identity_material_run_id,identity_material_job_id,
                       identity_material_kek_id,identity_material_wrapped_dek,identity_material_dek_nonce,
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
            identity.kek_id,
            identity.wrapped_dek,
            identity.dek_nonce,
            identity.nonce,
            identity.ciphertext,
        )
    return Seed(old, new, a, b, source, binding, canary, pair, tenant, identity)


async def _untouched(meta: MetaDb) -> bytes:
    """Hash complete synthetic envelopes for migration preservation, never print bytes."""
    h = hashlib.sha256()
    for query in (
        "SELECT * FROM df.platform_secrets ORDER BY name",
        "SELECT * FROM df.sealed_secrets ORDER BY id",
        "SELECT * FROM df.master_sync_state ORDER BY tenant_id,master_sync_id,identity_digest",
    ):
        h.update(repr(await meta.owner_fetch(query)).encode())
    return h.digest()


async def _payload_witness(meta: MetaDb) -> bytes:
    """Stable payload/AAD fields and business timestamps, excluding wrapped DEKs."""
    h = hashlib.sha256()
    for query in (
        "SELECT name,version,nonce,ciphertext,updated_at FROM df.platform_secrets ORDER BY name",
        "SELECT tenant_id,id,owner_kind,owner_id,version,nonce,ciphertext,updated_at"
        " FROM df.sealed_secrets ORDER BY id",
        "SELECT tenant_id,master_sync_id,identity_digest,payload_digest,last_written_at,"
        "identity_material_source_dataset_id,identity_material_config_digest,identity_material_run_id,"
        "identity_material_job_id,identity_material_nonce,identity_material_ciphertext"
        " FROM df.master_sync_state",
    ):
        h.update(repr(await meta.owner_fetch(query)).encode())
    return h.digest()


@pytest.mark.live
@pytest.mark.security
def test_forward_epoch_fence_actual_three_envelope_stores(ns_empty_db: MetaDb) -> None:
    async def main() -> None:
        files = [m for m in load_migrations() if m.version <= "0018_key_epoch_fence"]
        assert files[-1].version == "0018_key_epoch_fence" and files[-2].version.startswith("0017_")
        await migrate(Secret(ns_empty_db.owner_dsn), "synthetic-epoch", files[:-1])
        seed = await with_db(ns_empty_db, _seed)
        before = await _untouched(ns_empty_db)
        result = await migrate(Secret(ns_empty_db.owner_dsn), "synthetic-epoch", files)
        assert result.applied == ("0018_key_epoch_fence",)
        assert await _untouched(ns_empty_db) == before
        state = (
            await ns_empty_db.owner_fetch(
                "SELECT phase,active_kek_id,other_kek_id,generation FROM df.key_epoch_state"
            )
        )[0]
        assert (
            state["phase"],
            state["active_kek_id"],
            state["other_kek_id"],
            state["generation"],
        ) == ("legacy_unverified", None, None, 1)
        assert (await ns_empty_db.owner_fetch("SELECT count(*) AS n FROM df.key_epoch_canaries"))[
            0
        ]["n"] == 0

        async def body(db: Database) -> None:
            old_canary = EpochCanary(1, 1, seed.platform_canary)
            new = seal(seed.new, CANARY_PLAINTEXT, platform_aad(canary_name(2), 1), 2)
            new_canary = EpochCanary(2, 1, new)
            canaries = {1: old_canary, 2: new_canary}
            # Initial migration has not fenced old writes or asserted health.
            fresh_old = seal(
                seed.old, b"synthetic updated credential", credential_aad(seed.a, seed.source, 1), 1
            )

            async def replace_tenant(value: Sealed) -> None:
                async with db.in_tenant(seed.a) as tx:
                    await tx.execute(
                        """UPDATE df.sealed_secrets SET kek_id=$2,wrapped_dek=$3,dek_nonce=$4,
                                       nonce=$5,ciphertext=$6 WHERE owner_id=$1""",
                        seed.source,
                        value.kek_id,
                        value.wrapped_dek,
                        value.dek_nonce,
                        value.nonce,
                        value.ciphertext,
                    )

            async def replace_platform(name: str, value: Sealed) -> None:
                async with db.platform() as tx:
                    await tx.execute(
                        """UPDATE df.platform_secrets SET kek_id=$2,wrapped_dek=$3,dek_nonce=$4,
                                       nonce=$5,ciphertext=$6 WHERE name=$1""",
                        name,
                        value.kek_id,
                        value.wrapped_dek,
                        value.dek_nonce,
                        value.nonce,
                        value.ciphertext,
                    )

            async def replace_identity(value: Sealed) -> None:
                async with db.in_tenant(seed.b) as tx:
                    await tx.execute(
                        """UPDATE df.master_sync_state SET identity_material_kek_id=$2,
                        identity_material_wrapped_dek=$3,identity_material_dek_nonce=$4,
                        identity_material_nonce=$5,identity_material_ciphertext=$6
                        WHERE master_sync_id=$1""",
                        seed.binding.mapping_id,
                        value.kek_id,
                        value.wrapped_dek,
                        value.dek_nonce,
                        value.nonce,
                        value.ciphertext,
                    )

            await replace_tenant(fresh_old)
            with pytest.raises(InsufficientPrivilege):
                async with db.platform() as tx:
                    await tx.execute("UPDATE df.key_epoch_state SET generation=2")
            for row in (old_canary, new_canary):
                await ns_empty_db.owner_fetch(
                    """INSERT INTO df.key_epoch_canaries(kek_id,version,wrapped_dek,
                    dek_nonce,nonce,ciphertext) VALUES($1,1,$2,$3,$4,$5) RETURNING kek_id""",
                    row.epoch,
                    row.sealed.wrapped_dek,
                    row.sealed.dek_nonce,
                    row.sealed.nonce,
                    row.sealed.ciphertext,
                )

            async def transition(
                phase: str, active: int, other: int | None, generation: int
            ) -> None:
                rows = await ns_empty_db.owner_fetch(
                    """UPDATE df.key_epoch_state SET phase=$1,active_kek_id=$2,
                    other_kek_id=$3,generation=$4 WHERE generation=$4-1 RETURNING generation""",
                    phase,
                    active,
                    other,
                    generation,
                )
                assert len(rows) == 1

            await transition("stable", 1, None, 2)
            await transition("prepared", 1, 2, 3)
            with pytest.raises(asyncpg.CheckViolationError):
                await ns_empty_db.owner_fetch(
                    "UPDATE df.key_epoch_state SET phase='verified',active_kek_id=2,"
                    "other_kek_id=1,generation=4 RETURNING generation"
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await ns_empty_db.owner_fetch(
                    "UPDATE df.key_epoch_canaries SET version=version "
                    "WHERE kek_id=1 RETURNING kek_id"
                )
            ready = resolve_keyring(EpochState("prepared", 1, 2, 3), canaries, seed.old)
            assert ready.writable
            fresh_old = ready.seal_active(
                b"synthetic prepared legacy", credential_aad(seed.a, seed.source, 1)
            )
            await replace_tenant(fresh_old)
            premature = seal(
                seed.new, b"synthetic premature", credential_aad(seed.a, seed.source, 1), 2
            )
            with pytest.raises(CheckViolation):
                await replace_tenant(premature)
            await transition("rewrapping", 2, 1, 4)
            for writer, value in (
                (
                    replace_tenant,
                    seal(seed.old, b"old writer", credential_aad(seed.a, seed.source, 1), 1),
                ),
                (replace_identity, seal(seed.old, b"old identity writer", _aad(seed.binding), 1)),
            ):
                with pytest.raises(CheckViolation):
                    await writer(value)
            with pytest.raises(CheckViolation):
                await replace_platform(
                    "zens_client_secret",
                    seal(
                        seed.old, b"old platform writer", platform_aad("zens_client_secret", 1), 1
                    ),
                )
            # Existing metadata-only business update is not a new wrap.
            async with db.in_tenant(seed.b) as tx:
                await tx.execute(
                    "UPDATE df.master_sync_state SET "
                    "last_written_at=last_written_at+interval '1 second'"
                )
            stable_payload = await _payload_witness(ns_empty_db)
            ring = resolve_keyring(EpochState("rewrapping", 2, 1, 4), canaries, seed.new, seed.old)
            await replace_platform(
                CANARY_NAME,
                ring.rewrap_to_active(seed.platform_canary, platform_aad(CANARY_NAME, 1)),
            )
            await replace_platform(
                "zens_client_secret",
                ring.rewrap_to_active(seed.platform_pair, platform_aad("zens_client_secret", 1)),
            )
            await replace_tenant(
                ring.rewrap_to_active(fresh_old, credential_aad(seed.a, seed.source, 1))
            )
            await replace_identity(ring.rewrap_to_active(seed.identity, _aad(seed.binding)))
            assert await _payload_witness(ns_empty_db) == stable_payload
            async with db.in_tenant(seed.b) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.sealed_secrets WHERE owner_id=$1", seed.source
                    )
                    == 0
                )
            wrong_scope = uuid4()
            fresh = ring.seal_active(
                b"synthetic wrong-scope fixture", credential_aad(seed.a, wrong_scope, 1)
            )
            with pytest.raises(InsufficientPrivilege):
                async with db.in_tenant(seed.b) as tx:
                    await tx.execute(
                        """INSERT INTO df.sealed_secrets(tenant_id,owner_kind,owner_id,
                        version,kek_id,
                        wrapped_dek,dek_nonce,nonce,ciphertext)
                      VALUES($1,'source_credential',$2,1,$3,$4,$5,$6,$7)""",
                        seed.a,
                        wrong_scope,
                        fresh.kek_id,
                        fresh.wrapped_dek,
                        fresh.dek_nonce,
                        fresh.nonce,
                        fresh.ciphertext,
                    )
            # A real state-row lock protects an in-flight envelope write until
            # commit. Probe with NOWAIT; never use a timing-only assertion.
            async with db.in_tenant(seed.a) as tx:
                current = ring.seal_active(
                    b"synthetic next", credential_aad(seed.a, seed.source, 1)
                )
                await tx.execute(
                    """UPDATE df.sealed_secrets SET wrapped_dek=$2,dek_nonce=$3,
                                  nonce=$4,ciphertext=$5
                                  WHERE owner_id=$1""",
                    seed.source,
                    current.wrapped_dek,
                    current.dek_nonce,
                    current.nonce,
                    current.ciphertext,
                )
                with pytest.raises(asyncpg.LockNotAvailableError):
                    await ns_empty_db.owner_fetch(
                        "SELECT generation FROM df.key_epoch_state FOR UPDATE NOWAIT"
                    )
            for query in (
                "SELECT count(*) AS n FROM df.platform_secrets WHERE kek_id <> 2",
                "SELECT count(*) AS n FROM df.sealed_secrets WHERE kek_id <> 2",
                "SELECT count(*) AS n FROM df.master_sync_state "
                "WHERE identity_material_kek_id <> 2",
            ):
                assert (await ns_empty_db.owner_fetch(query))[0]["n"] == 0
            # Fixture-only terminal transition, not actual deployment drain proof.
            await transition("verified", 2, 1, 5)
            assert (
                await ns_empty_db.owner_fetch("SELECT status FROM df.tenants WHERE id=$1", seed.b)
            )[0]["status"] == "suspended"
            with pytest.raises(asyncpg.CheckViolationError):
                await ns_empty_db.owner_fetch("DELETE FROM df.key_epoch_state RETURNING singleton")

        await with_db(ns_empty_db, body)

    run(main())
