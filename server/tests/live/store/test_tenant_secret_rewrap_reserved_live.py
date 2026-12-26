"""Unrun actual PG fixture for the reserved single-envelope helper.

Synthetic only. This would explicitly claim test credential_rewrap queue rows,
not register a production worker, initialize a real rotation, or run any
external connector. The helper remains unregistered.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import cast
from uuid import UUID, uuid4

import pytest

from datafoundation.actions.runs import Actions, Caller
from datafoundation.config import Secret
from datafoundation.connect.repository import create_database_source, load_password
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.jobs.queue import Job, claim, enqueue
from datafoundation.store import Database, Row, Tx
from datafoundation.store import tenant_secret_rewrap_reserved as reserved
from datafoundation.store.key_epoch import EpochKeyring
from datafoundation.store.sealing import Sealed, seal
from datafoundation.store.tenant_secret_rewrap_reserved import (
    OwnerKind,
    ReservedEnvelope,
    ReservedLease,
    RewrapRefused,
    rewrap_one_reserved,
)
from tests.live.actions.test_runs_live import SyntheticBackend
from tests.live.connect.test_source_epoch_live import _prepared
from tests.live.store.test_key_epoch_db_live import _transition
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]
_WORKER = "synthetic-rewrap:1"


async def _source(db: Database, tenant: UUID, owner: UUID, key: str, old: Secret) -> UUID:
    async with db.in_tenant(tenant) as tx:
        return await create_database_source(
            tx,
            tenant,
            owner,
            DatabaseSource(
                key,
                key,
                "postgresql",
                PostgresConfig(
                    host="fixture.test", database="synthetic", username="reader", sslmode="require"
                ),
            ),
            old,
            Secret("synthetic-only-local-password"),
        )


async def _action(
    db: Database, tenant: UUID, owner: UUID, old: Secret
) -> tuple[Actions, SyntheticBackend, Caller, UUID, UUID]:
    source, action = uuid4(), uuid4()
    async with db.in_tenant(tenant) as tx:
        await tx.execute(
            "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
        )
        await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        await tx.execute(
            """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id,
               lifecycle,allow_actions) VALUES($1,$2,'rrorders','Orders','http_api',2,$3,
               'enabled',true)""",
            source,
            tenant,
            owner,
        )
        await tx.execute(
            """INSERT INTO df.actions(id,tenant_id,key,name,description,source_id,target,
               params_schema,confirm_template,enabled,agent_enabled,owner_id)
               VALUES($1,$2,'rrship','Ship','Synthetic reserved action',$3,$4::jsonb,$5::jsonb,
               'Ship {{params.order}} code {{params.private_code}}',true,true,$6)""",
            action,
            tenant,
            source,
            json.dumps({"kind": "http", "write_endpoint": "ship"}),
            json.dumps(
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["order", "private_code"],
                    "properties": {
                        "order": {"type": "string", "maxLength": 20},
                        "private_code": {"type": "string", "maxLength": 30, "x-df-sensitive": True},
                    },
                }
            ),
            owner,
        )
    backend = SyntheticBackend()
    service = Actions(db, old, backend)
    caller = Caller(tenant, owner, "web", uuid4())
    proposal = await service.propose(
        caller,
        action,
        {
            "order": "rr-fixture",
            "private_code": "fixture-secret",
        },
    )
    assert proposal.status == "pending_confirmation" and backend.executions == 0
    return service, backend, caller, action, proposal.id


async def _row(db: Database, tenant: UUID, owner: UUID, kind: str) -> Row:
    async with db.in_tenant(tenant) as tx:
        row = await tx.fetchrow(
            """SELECT id,tenant_id,owner_kind,owner_id,version,alg,kek_id,wrapped_dek,
               dek_nonce,nonce,ciphertext,created_at,updated_at
               FROM df.sealed_secrets WHERE tenant_id=$1 AND owner_id=$2 AND owner_kind=$3""",
            tenant,
            owner,
            kind,
        )
        if row is None:
            raise AssertionError("synthetic envelope missing")
        return row


def _item(row: Row) -> ReservedEnvelope:
    return ReservedEnvelope(
        row["tenant_id"],
        row["id"],
        cast(OwnerKind, row["owner_kind"]),
        row["owner_id"],
        row["version"],
    )


def _unchanged(a: Row, b: Row) -> None:
    if dict(a) != dict(b):
        raise AssertionError("synthetic denied envelope changed")


def _wrap_only(before: Row, after: Row) -> None:
    # Do not let a failure print envelope values via pytest introspection.
    for field in before.keys():
        if field not in {"kek_id", "wrapped_dek", "dek_nonce"} and before[field] != after[field]:
            raise AssertionError("unexpected synthetic business/envelope field change")
    if (
        before["kek_id"] != 1
        or after["kek_id"] != 2
        or before["wrapped_dek"] == after["wrapped_dek"]
        or before["dek_nonce"] == after["dek_nonce"]
    ):
        raise AssertionError("synthetic DEK rewrap not observed")


async def _claim(db: Database, tenant: UUID) -> tuple[Job, ReservedLease]:
    async with db.in_tenant(tenant) as tx:
        job_id = await enqueue(
            tx,
            tenant_id=tenant,
            kind="credential_rewrap",
            idempotency_key=f"rewrap:2:{tenant}",
        )
        assert job_id is not None
    job = await claim(db, ("credential_rewrap",), 1, _WORKER)
    assert job and job.id == job_id and job.tenant_id == tenant
    return job, ReservedLease(job.id, job.locked_by, job.attempts)


async def _insert_lake_orphan_fixture(db: Database, tenant: UUID, old: Secret) -> None:
    # Intentional synthetic legacy orphan: no actual catalog/role/provisioning
    # attempt is created. The reserved helper must refuse the kind outright,
    # without claiming any lake journal lifecycle was proven.
    value = seal(old, b"synthetic-local", f"{tenant}|{tenant}|1".encode(), 1)
    async with db.in_tenant(tenant) as tx:
        await tx.execute(
            """INSERT INTO df.sealed_secrets(tenant_id,owner_kind,owner_id,version,kek_id,
              wrapped_dek,dek_nonce,nonce,ciphertext)
              VALUES($1,'lake_catalog_password',$1,1,$2,$3,$4,$5,$6)""",
            tenant,
            value.kek_id,
            value.wrapped_dek,
            value.dek_nonce,
            value.nonce,
            value.ciphertext,
        )


async def _historical_corrupt_wrap(db: Database, tenant: UUID, source: UUID, value: Sealed) -> None:
    # Explicit negative legacy fixture only, before active epoch adoption.
    # This is never claimed to be an ordinary production writer path.
    async with db.in_tenant(tenant) as tx:
        status = await tx.execute(
            """UPDATE df.sealed_secrets SET kek_id=$3,wrapped_dek=$4,dek_nonce=$5,
               nonce=$6,ciphertext=$7 WHERE tenant_id=$1 AND owner_id=$2
               AND owner_kind='source_credential'""",
            tenant,
            source,
            value.kek_id,
            value.wrapped_dek,
            value.dek_nonce,
            value.nonce,
            value.ciphertext,
        )
        assert status == "UPDATE 1"


def test_actual_reserved_rewrap_active_lease_source_and_action(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        old, new = Secret(random_key()), Secret(random_key())
        await initialize_source_epoch(db, old)
        tenant, outsider = await new_tenant(db), await new_tenant(db)
        member = await new_member(db, tenant, identity="owner")
        source = await _source(db, tenant, member.user_id, "rrsource", old)
        _service, backend, caller, action, run_id = await _action(db, tenant, member.user_id, old)
        source_before = await _row(db, tenant, source, "source_credential")
        action_before = await _row(db, tenant, run_id, "action_params")
        item, action_item = _item(source_before), _item(action_before)
        job, lease = await _claim(db, tenant)

        # Actual inherited legacy and prepared standby states never authorize a rewrap.
        with pytest.raises(RewrapRefused):
            await rewrap_one_reserved(db, new, old, item, lease)
        _unchanged(source_before, await _row(db, tenant, source, "source_credential"))
        await _prepared(migrated_db, old, new)
        with pytest.raises(RewrapRefused):
            await rewrap_one_reserved(db, new, old, item, lease)
        await _transition(migrated_db, "rewrapping", 2, 1, 4)

        # Genuine lease with forged/wrong owner, version, tenant, lease
        # attempt or current key cannot touch the real row.
        for wrong in (
            replace(item, owner_id=uuid4()),
            replace(item, version=item.version + 1),
            replace(item, secret_id=uuid4()),
            replace(item, tenant=outsider),
        ):
            with pytest.raises(RewrapRefused):
                await rewrap_one_reserved(db, new, old, wrong, lease)
        for bad_lease in (
            replace(lease, attempts=lease.attempts + 1),
            replace(lease, locked_by="synthetic-other:1"),
        ):
            with pytest.raises(RewrapRefused):
                await rewrap_one_reserved(db, new, old, item, bad_lease)
        with pytest.raises(RewrapRefused):
            await rewrap_one_reserved(db, old, new, item, lease)
        _unchanged(source_before, await _row(db, tenant, source, "source_credential"))
        _unchanged(action_before, await _row(db, tenant, run_id, "action_params"))

        assert await rewrap_one_reserved(db, new, old, item, lease) == "rewrapped"
        assert await rewrap_one_reserved(db, new, old, action_item, lease) == "rewrapped"
        source_after = await _row(db, tenant, source, "source_credential")
        action_after = await _row(db, tenant, run_id, "action_params")
        _wrap_only(source_before, source_after)
        _wrap_only(action_before, action_after)
        assert await rewrap_one_reserved(db, new, old, item, lease) == "already_current"
        assert await rewrap_one_reserved(db, new, old, action_item, lease) == "already_current"
        _unchanged(source_after, await _row(db, tenant, source, "source_credential"))
        _unchanged(action_after, await _row(db, tenant, run_id, "action_params"))
        # Independent actual business readers prove synthetic payload integrity,
        # without the reserved rewrap component decrypting business content.
        async with db.in_tenant(tenant) as tx:
            password = await load_password(tx, tenant, source, item.version, new, previous=old)
            if password != Secret("synthetic-only-local-password"):
                raise AssertionError("synthetic source credential changed")
        current_actions = Actions(db, new, backend, previous=old)
        reused = await current_actions.propose(
            caller,
            action,
            {
                "order": "rr-fixture",
                "private_code": "fixture-secret",
            },
        )
        assert reused.id == run_id and reused.reused and backend.executions == 0

        # A genuine expired lease is no longer usable, even for an already
        # current envelope. Reclaim the same actual job/next attempt, but do
        # not register/finish a whole-store credential_rewrap job.
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.df_jobs SET locked_until=clock_timestamp()-interval '1 second' "
                "WHERE id=$1",
                job.id,
            )
        with pytest.raises(RewrapRefused):
            await rewrap_one_reserved(db, new, old, item, lease)
        reclaimed = await claim(db, ("credential_rewrap",), 1, "synthetic-rewrap:2")
        assert reclaimed and reclaimed.id == job.id and reclaimed.attempts == job.attempts + 1
        next_lease = ReservedLease(reclaimed.id, reclaimed.locked_by, reclaimed.attempts)
        assert await rewrap_one_reserved(db, new, old, item, next_lease) == "already_current"
        _unchanged(source_after, await _row(db, tenant, source, "source_credential"))

    run(with_db(migrated_db, body))


def test_actual_reserved_rewrap_historical_corruption_lake_suspended_failclosed(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> None:
        old, new = Secret(random_key()), Secret(random_key())
        await initialize_source_epoch(db, old)
        tenant = await new_tenant(db)
        member = await new_member(db, tenant, identity="owner")
        items = []
        # Legacy fixture, deliberately wrong labels/AAD. Current product
        # readers must not be used to construct or repair this corrupted input.
        for key, wrapper, epoch, wrong_aad in (
            ("rrmixed", new, 1, False),
            ("rrunknown", old, 9, False),
            ("rrcurrentbad", old, 2, False),
            ("rraadtampered", old, 1, True),
        ):
            source = await _source(db, tenant, member.user_id, key, old)
            value = seal(
                wrapper,
                b"synthetic-local",
                b"wrong-aad" if wrong_aad else f"{tenant}|{source}|1".encode(),
                epoch,
            )
            await _historical_corrupt_wrap(db, tenant, source, value)
            items.append(await _row(db, tenant, source, "source_credential"))
        await _insert_lake_orphan_fixture(db, tenant, old)
        lake = await _row(db, tenant, tenant, "lake_catalog_password")
        healthy_source = await _source(db, tenant, member.user_id, "rrhealthy", old)
        healthy = await _row(db, tenant, healthy_source, "source_credential")
        job, lease = await _claim(db, tenant)
        await _prepared(migrated_db, old, new)
        await _transition(migrated_db, "rewrapping", 2, 1, 4)
        for row in (*items, lake):
            with pytest.raises(RewrapRefused):
                await rewrap_one_reserved(db, new, old, _item(row), lease)
            _unchanged(row, await _row(db, tenant, row["owner_id"], row["owner_kind"]))

        # Synthetic control leaves the *real leased job* intact, to prove
        # the explicit tenant-active gate, rather than merely losing lease.
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET status='suspended',suspended_reason='operator' WHERE id=$1",
                tenant,
            )
            assert (
                await tx.fetchval(
                    "SELECT status='running' AND locked_until>=clock_timestamp() "
                    "FROM df.df_jobs WHERE id=$1",
                    job.id,
                )
                is True
            )
        with pytest.raises(RewrapRefused):
            await rewrap_one_reserved(db, new, old, _item(healthy), lease)
        _unchanged(healthy, await _row(db, tenant, healthy_source, "source_credential"))
        # Normal queue claim also refuses suspended tenant, even an expired lease.
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.df_jobs SET locked_until=clock_timestamp()-interval '1 second' "
                "WHERE id=$1",
                job.id,
            )
        assert await claim(db, ("credential_rewrap",), 1, "synthetic-rewrap:2") is None

    run(with_db(migrated_db, body))


def test_actual_reserved_rewrap_after_cas_expired_lease_rolls_back(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body(db: Database) -> None:
        old, new = Secret(random_key()), Secret(random_key())
        await initialize_source_epoch(db, old)
        tenant = await new_tenant(db)
        member = await new_member(db, tenant, identity="owner")
        source = await _source(db, tenant, member.user_id, "rrrollback", old)
        before = await _row(db, tenant, source, "source_credential")
        job, lease = await _claim(db, tenant)
        await _prepared(migrated_db, old, new)
        await _transition(migrated_db, "rewrapping", 2, 1, 4)
        async with db.in_tenant(tenant) as tx:
            deadline = await tx.fetchval(
                "UPDATE df.df_jobs SET locked_until=clock_timestamp()+interval '3 seconds' "
                "WHERE id=$1 RETURNING locked_until",
                job.id,
            )
        actual = reserved._same_epoch
        calls = 0
        observed_update = False

        async def delay_after_actual_cas(
            tx: Tx, current: Secret, previous: Secret, initial: EpochKeyring
        ) -> None:
            nonlocal calls, observed_update
            # Keep every real epoch/canary check. The timing control only
            # waits for the genuine DB deadline after observing the CAS.
            await actual(tx, current, previous, initial)
            calls += 1
            if calls == 2:
                assert (
                    await tx.fetchval(
                        "SELECT kek_id FROM df.sealed_secrets WHERE id=$1", before["id"]
                    )
                    == 2
                )
                observed_update = True
                now = await tx.fetchval("SELECT clock_timestamp()")
                await asyncio.sleep(max(0.0, (deadline - now).total_seconds()) + 0.1)

        monkeypatch.setattr(reserved, "_same_epoch", delay_after_actual_cas)
        with pytest.raises(RewrapRefused):
            await rewrap_one_reserved(db, new, old, _item(before), lease)
        assert observed_update and calls == 2
        # This read uses a new real transaction, not the paused transaction.
        _unchanged(before, await _row(db, tenant, source, "source_credential"))
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval(
                    "SELECT locked_until<clock_timestamp() FROM df.df_jobs WHERE id=$1", job.id
                )
                is True
            )

    run(with_db(migrated_db, body))
