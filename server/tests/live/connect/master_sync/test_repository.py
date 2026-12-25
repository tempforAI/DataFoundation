import base64
import json
from dataclasses import replace
from uuid import UUID, uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.connect.master_sync.execution import ItemOutcome
from datafoundation.connect.master_sync.mapping import DeletePolicy, MappingError, ValidatedMapping
from datafoundation.connect.master_sync.planner import build_plan
from datafoundation.connect.master_sync.repository import (
    commit_batch,
    finish_none,
    load_known,
    prepare_run,
    read_missing_identity_material,
)
from datafoundation.store import Database, migrate
from tests.connect.master_sync.test_master_sync import CTX, VM, M, T
from tests.live.connect.test_source_epoch_live import _prepared
from tests.live.store.test_key_epoch_db_live import _transition
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import APP_VERSION, with_db
from tests.support.source_epoch import initialize_source_epoch

pytestmark = [pytest.mark.live, pytest.mark.security]


async def seed(db: Database, mapping: ValidatedMapping = VM) -> None:
    from datafoundation.connect.master_sync.mapping import mapping_document

    spec = mapping.spec
    doc = mapping_document(spec)
    async with db.in_tenant(spec.tenant_id) as tx:
        await tx.execute("INSERT INTO df.tenants(id) VALUES($1)", spec.tenant_id)
        await tx.execute(
            """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
               VALUES($1,$2,'raw','assets','lake','ducklake','upload',$3)""",
            spec.source_dataset_id,
            spec.tenant_id,
            spec.owner_id,
        )
        await tx.execute(
            """INSERT INTO df.master_syncs(id,tenant_id,key,name,source_dataset_id,object_type,
                 identity,fields,filter,schedule,delete_policy,batch_size,enabled,owner_id)
               VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb,$9,'{"type":"manual"}',
                      $10::jsonb,$11,true,$12)""",
            spec.id,
            spec.tenant_id,
            spec.key,
            spec.name,
            spec.source_dataset_id,
            spec.object_type,
            json.dumps(doc["identity"]),
            json.dumps(doc["fields"]),
            spec.filter_sql,
            json.dumps(doc["delete_policy"]),
            spec.batch_size,
            spec.owner_id,
        )


async def new_run(db: Database, mapping: ValidatedMapping = VM) -> tuple[UUID, UUID]:
    rid, jid = uuid4(), uuid4()
    async with db.in_tenant(mapping.spec.tenant_id) as tx:
        await tx.execute(
            """INSERT INTO df.master_sync_runs(id,tenant_id,master_sync_id,trigger,status,job_id)
               VALUES($1,$2,$3,'manual','running',$4)""",
            rid,
            mapping.spec.tenant_id,
            mapping.spec.id,
            jid,
        )
    return rid, jid


def test_forward_11_to_12_keeps_legacy_digest_but_no_identity(ns_empty_db: MetaDb) -> None:
    files = migrate.load_migrations()
    previous = [f for f in files if f.version < "0012_master_sync_identity"]
    assert len(previous) == 11
    run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, previous))

    async def old(db: Database) -> None:
        await seed(db)
        async with db.in_tenant(T) as tx:
            await tx.execute(
                """INSERT INTO df.master_sync_state(tenant_id,master_sync_id,identity_digest,
                    payload_digest,record_id) VALUES($1,$2,$3,$4,$5)""",
                T,
                M,
                bytes(32),
                b"x" * 32,
                uuid4(),
            )

    run(with_db(ns_empty_db, old))
    through_master = [f for f in files if f.version <= "0012_master_sync_identity"]
    report = run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, through_master))
    assert report.applied == ("0012_master_sync_identity",)

    async def verify(db: Database) -> None:
        async with db.in_tenant(T) as tx:
            row = await tx.fetchrow("SELECT * FROM df.master_sync_state")
            assert row and row["identity_digest"] == bytes(32)
            assert row["identity_material_version"] is None
        fake_mark = replace(
            VM, spec=replace(VM.spec, delete_policy=DeletePolicy("mark", "name", "x"))
        )
        secret = Secret(base64.b64encode(bytes(32)).decode())
        with pytest.raises(MappingError, match="identity_material_unavailable"):
            await read_missing_identity_material(db, fake_mark, (bytes(32),), secret)

    run(with_db(ns_empty_db, verify))
    # Keep the exact 11 -> 12 proof above, then exercise every later forward
    # migration without assuming that 0012 is the repository's latest version.
    report = run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION))
    assert report.applied == tuple(
        f.version for f in files if f.version > "0012_master_sync_identity"
    )
    run(with_db(ns_empty_db, verify))


def test_fresh_durable_checkpoint_and_missing_none(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        await seed(db)
        rid, jid = await new_run(db)
        plan = build_plan(VM, [{"code": "a", "name": "A"}, {"code": "b", "name": "B"}], CTX, {})
        assert await prepare_run(db, VM, rid, jid, plan) is None
        one = plan.rows[:1]
        outcome = (ItemOutcome(0, "created", uuid4(), 1),)
        await commit_batch(db, VM, rid, jid, plan, one, outcome, one[-1].identity_digest)
        assert await prepare_run(db, VM, rid, jid, plan) == one[-1].identity_digest
        with pytest.raises(MappingError, match="checkpoint_conflict"):
            await commit_batch(db, VM, rid, jid, plan, one, outcome, one[-1].identity_digest)
        with pytest.raises(MappingError, match="source_snapshot_changed"):
            await prepare_run(db, VM, rid, jid, build_plan(VM, [], CTX, {}))
        with pytest.raises(MappingError, match="run_incomplete"):
            await finish_none(db, VM, rid, jid, plan)
        two = plan.rows[1:]
        await commit_batch(
            db,
            VM,
            rid,
            jid,
            plan,
            two,
            (ItemOutcome(0, "created", uuid4(), 1),),
            two[-1].identity_digest,
        )
        await finish_none(db, VM, rid, jid, plan)
        known = await load_known(db, T, M)
        assert len(known) == 2
        rid2, jid2 = await new_run(db)
        absent = build_plan(VM, [{"code": "a", "name": "A"}], CTX, known)
        assert not absent.rows and absent.missing_in_source == 1
        await prepare_run(db, VM, rid2, jid2, absent)
        await finish_none(db, VM, rid2, jid2, absent)
        async with db.in_tenant(T) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.master_sync_state") == 2
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.master_sync_state WHERE missing_since IS NOT NULL"
                )
                == 1
            )
            row = await tx.fetchrow(
                "SELECT status,sent,created FROM df.master_sync_runs WHERE id=$1", rid
            )
            assert row and dict(row) == {"status": "succeeded", "sent": 2, "created": 2}

    run(with_db(migrated_db, body))


def test_sealed_identity_cross_tenant_wrong_aad_and_no_mark_execution(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        # Explicit synthetic material preparation only; actual default validator rejects mark.
        mapping = replace(
            VM, spec=replace(VM.spec, delete_policy=DeletePolicy("mark", "name", "x"))
        )
        await seed(db, mapping)
        rid, jid = await new_run(db, mapping)
        plan = build_plan(mapping, [{"code": "private-seed-value", "name": "N"}], CTX, {})
        await prepare_run(db, mapping, rid, jid, plan)
        master = Secret(base64.b64encode(bytes(range(32))).decode())
        await initialize_source_epoch(db, master)
        digest = plan.rows[0].identity_digest
        await commit_batch(
            db,
            mapping,
            rid,
            jid,
            plan,
            plan.rows,
            (ItemOutcome(0, "created", uuid4(), 1),),
            digest,
            master_key=master,
            retain_identity=True,
        )
        assert await read_missing_identity_material(db, mapping, (digest,), master) == (
            {"code": "private-seed-value"},
        )
        async with db.in_tenant(T) as tx:
            row = await tx.fetchrow("SELECT * FROM df.master_sync_state")
            assert row and b"private-seed-value" not in row["identity_material_ciphertext"]
            await tx.execute("UPDATE df.master_sync_state SET identity_material_run_id=$1", uuid4())
        with pytest.raises(MappingError, match="identity_material_unavailable"):
            await read_missing_identity_material(db, mapping, (digest,), master)
        outsider = uuid4()
        async with db.in_tenant(outsider) as tx:
            await tx.execute("INSERT INTO df.tenants(id) VALUES($1)", outsider)
        with pytest.raises(MappingError, match="identity_material_unavailable"):
            await read_missing_identity_material(
                db,
                replace(mapping, spec=replace(mapping.spec, tenant_id=outsider)),
                (digest,),
                master,
            )
        with pytest.raises(MappingError, match="delete_mark_requires_existing_only_upsert"):
            await finish_none(db, mapping, rid, jid, plan)

    run(with_db(migrated_db, body))


def test_material_epoch_actual_previous_read_and_stale_write_refusal(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        mapping = replace(
            VM, spec=replace(VM.spec, delete_policy=DeletePolicy("mark", "name", "x"))
        )
        await seed(db, mapping)
        old, next_key = Secret(random_key()), Secret(random_key())
        await initialize_source_epoch(db, old)
        rid, jid = await new_run(db, mapping)
        plan = build_plan(
            mapping, [{"code": "first", "name": "A"}, {"code": "second", "name": "B"}], CTX, {}
        )
        await prepare_run(db, mapping, rid, jid, plan)
        first, second = plan.rows
        first_result = (ItemOutcome(0, "created", uuid4(), 1),)
        second_result = (ItemOutcome(0, "created", uuid4(), 1),)
        await commit_batch(
            db,
            mapping,
            rid,
            jid,
            plan,
            (first,),
            first_result,
            first.identity_digest,
            master_key=old,
            retain_identity=True,
        )
        await _prepared(migrated_db, old, next_key)
        with pytest.raises(MappingError, match="identity_material_unavailable"):
            await read_missing_identity_material(
                db,
                mapping,
                (first.identity_digest,),
                next_key,
                master_key_previous=old,
            )
        await _transition(migrated_db, "rewrapping", 2, 1, 4)
        with pytest.raises(MappingError, match="identity_material_unavailable"):
            await read_missing_identity_material(db, mapping, (first.identity_digest,), old)
        with pytest.raises(MappingError, match="identity_material_unavailable"):
            await commit_batch(
                db,
                mapping,
                rid,
                jid,
                plan,
                (second,),
                second_result,
                second.identity_digest,
                master_key=old,
                retain_identity=True,
            )
        async with db.in_tenant(T) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.master_sync_state") == 1
            assert (
                await tx.fetchval("SELECT checkpoint FROM df.master_sync_runs WHERE id=$1", rid)
                == first.identity_digest
            )
        assert await read_missing_identity_material(
            db,
            mapping,
            (first.identity_digest,),
            next_key,
            master_key_previous=old,
        ) == ({"code": first.data["code"]},)
        # Explicit component-only commit of the same synthetic outcome, not a
        # repeated remote mutation. The actual mark execution gate stays off.
        await commit_batch(
            db,
            mapping,
            rid,
            jid,
            plan,
            (second,),
            second_result,
            second.identity_digest,
            master_key=next_key,
            master_key_previous=old,
            retain_identity=True,
        )
        async with db.in_tenant(T) as tx:
            rows = await tx.fetch(
                "SELECT identity_digest,identity_material_kek_id FROM df.master_sync_state "
                "ORDER BY identity_digest"
            )
            assert [r["identity_material_kek_id"] for r in rows] == [1, 2]
        assert await read_missing_identity_material(
            db,
            mapping,
            tuple(r.identity_digest for r in plan.rows),
            next_key,
            master_key_previous=old,
        ) == tuple({"code": r.data["code"]} for r in plan.rows)
        with pytest.raises(MappingError, match="delete_mark_requires_existing_only_upsert"):
            await finish_none(db, mapping, rid, jid, plan)

    run(with_db(migrated_db, body))
