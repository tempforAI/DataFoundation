from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import cast
from uuid import UUID, uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.connect.master_sync.execution import ItemOutcome
from datafoundation.connect.master_sync.mapping import (
    DeletePolicy,
    MappingError,
    ValidatedMapping,
    mapping_document,
)
from datafoundation.connect.master_sync.material import open_identity, seal_identity
from datafoundation.connect.master_sync.planner import KnownState, build_plan
from datafoundation.connect.master_sync.repository import (
    commit_batch,
    finish_none,
    load_known,
    prepare_run,
    read_missing_identity_material,
)
from datafoundation.store import Database, Tx
from datafoundation.store.db import Row
from tests.connect.master_sync.test_master_sync import CTX, VM, T
from tests.support.source_epoch import legacy_epoch_rows, synthetic_ring


class RecordedMeta:
    """A store-boundary model; real PostgreSQL/RLS independently verified in live tests."""

    def __init__(self, mapping: ValidatedMapping = VM) -> None:
        self.mapping = mapping
        spec = mapping.spec
        self.rid, self.jid = uuid4(), uuid4()
        self.run: dict[str, object] = dict(
            id=self.rid,
            job_id=self.jid,
            status="running",
            enabled=True,
            owner_id=spec.owner_id,
            source_dataset_id=spec.source_dataset_id,
            object_type=spec.object_type,
            full_reconcile=False,
            source_fingerprint=None,
            checkpoint=None,
            problems_count=0,
            **mapping_document(spec),
        )
        self.state: dict[bytes, dict[str, object]] = {}
        self.epoch_rows: list[Row] = []
        self.problems: list[tuple[object, ...]] = []
        self.operations: list[str] = []
        self.tenant = spec.tenant_id

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == self.tenant
        yield cast(Tx, self)

    async def fetchrow(self, sql: str, *args: object) -> Row | None:
        assert "df.master_sync_runs" in sql and "FOR UPDATE" in sql
        return self.run if args == (self.rid, self.mapping.spec.id, self.jid, self.tenant) else None

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        if "FROM df.key_epoch_state" in sql:
            return self.epoch_rows
        assert "df.master_sync_state" in sql
        if "ANY(" in sql:
            return [self.state[x] for x in cast(list[bytes], args[1]) if x in self.state]
        return list(self.state.values())

    async def execute(self, sql: str, *args: object) -> str:
        if "UPDATE df.master_sync_runs SET source_fingerprint" in sql:
            self.operations.append("prepare")
            keys = (
                "source_fingerprint",
                "source_rows",
                "invalid_rows",
                "duplicate_rows",
                "unchanged_skipped",
                "missing_in_source",
                "problems_count",
            )
            self.run.update(zip(keys, args[1:], strict=True))
        elif "INSERT INTO df.master_sync_problems" in sql:
            self.problems.append(args)
        elif "INSERT INTO df.master_sync_state" in sql:
            assert args[0] == self.tenant and args[1] == self.mapping.spec.id
            cols = (
                "tenant_id",
                "master_sync_id",
                "identity_digest",
                "payload_digest",
                "record_id",
                "identity_material_version",
                "identity_material_source_dataset_id",
                "identity_material_config_digest",
                "identity_material_run_id",
                "identity_material_job_id",
                "identity_material_kek_id",
                "identity_material_wrapped_dek",
                "identity_material_dek_nonce",
                "identity_material_nonce",
                "identity_material_ciphertext",
            )
            self.state[cast(bytes, args[2])] = dict(
                zip(cols, args, strict=True), marked_deleted=False, missing_since=None
            )
            self.operations.append("state")
        elif "UPDATE df.master_sync_runs SET sent" in sql:
            self.run["problems_count"] = args[6]
            self.run["checkpoint"] = args[7]
            self.operations.append("checkpoint")
        elif "UPDATE df.master_sync_state SET missing_since=NULL" in sql:
            for key in cast(list[bytes], args[1]):
                if key in self.state:
                    self.state[key]["missing_since"] = None
        elif "SET missing_since=COALESCE" in sql:
            for key in cast(list[bytes], args[1]):
                self.state[key]["missing_since"] = "synthetic"
        elif "UPDATE df.master_sync_runs SET status='succeeded'" in sql:
            self.run["status"] = "succeeded"
        else:
            raise AssertionError(sql)
        return "OK"


@pytest.mark.asyncio
async def test_checkpoint_fail_closed() -> None:
    meta = RecordedMeta()
    db = cast(Database, meta)
    plan = build_plan(
        VM,
        [{"code": "a", "name": "A"}, {"code": "b", "name": "B"}, {"code": None, "name": "bad"}],
        CTX,
        {},
    )
    with pytest.raises(MappingError, match="run_unavailable"):
        await prepare_run(db, VM, uuid4(), meta.jid, plan)
    changed = meta.run["fields"]
    meta.run["fields"] = []
    with pytest.raises(MappingError, match="mapping_changed"):
        await prepare_run(db, VM, meta.rid, meta.jid, plan)
    meta.run["fields"] = changed
    meta.run["full_reconcile"] = True
    with pytest.raises(MappingError, match="source_snapshot_changed"):
        await prepare_run(db, VM, meta.rid, meta.jid, plan)
    meta.run["full_reconcile"] = False
    assert await prepare_run(db, VM, meta.rid, meta.jid, plan) is None
    assert len(meta.problems) == 1
    with pytest.raises(MappingError, match="run_incomplete"):
        await finish_none(db, VM, meta.rid, meta.jid, plan)
    one = plan.rows[:1]
    ok = (ItemOutcome(0, "created", uuid4(), 1),)
    with pytest.raises(MappingError, match="invalid_batch"):
        await commit_batch(db, VM, meta.rid, meta.jid, plan, (), (), bytes(32))
    with pytest.raises(MappingError, match="invalid_batch"):
        await commit_batch(db, VM, meta.rid, meta.jid, plan, one, ok, bytes(32))
    with pytest.raises(MappingError, match="identity_material_unavailable"):
        await commit_batch(
            db,
            VM,
            meta.rid,
            meta.jid,
            plan,
            one,
            ok,
            one[-1].identity_digest,
            master_key=Secret("x"),
            retain_identity=True,
        )
    await commit_batch(db, VM, meta.rid, meta.jid, plan, one, ok, one[-1].identity_digest)
    assert meta.operations == ["prepare", "state", "checkpoint"]
    assert await prepare_run(db, VM, meta.rid, meta.jid, plan) == one[-1].identity_digest
    with pytest.raises(MappingError, match="checkpoint_conflict"):
        await commit_batch(db, VM, meta.rid, meta.jid, plan, one, ok, one[-1].identity_digest)
    two = plan.rows[1:]
    await commit_batch(
        db,
        VM,
        meta.rid,
        meta.jid,
        plan,
        two,
        (ItemOutcome(0, "failed", None, None, "record_in_flow"),),
        two[-1].identity_digest,
    )
    assert len(meta.problems) == 2
    await finish_none(db, VM, meta.rid, meta.jid, plan)
    assert meta.run["status"] == "succeeded"
    assert len(await load_known(db, T, VM.spec.id)) == 1


@pytest.mark.asyncio
async def test_material_and_mark_blocks() -> None:
    mapping = replace(VM, spec=replace(VM.spec, delete_policy=DeletePolicy("mark", "name", "x")))
    meta = RecordedMeta(mapping)
    db = cast(Database, meta)
    master = Secret(base64.b64encode(bytes(range(32))).decode())
    meta.epoch_rows = list(legacy_epoch_rows(master))
    ring = synthetic_ring(master)
    plan = build_plan(mapping, [{"code": "never-display-this", "name": "N"}], CTX, {})
    await prepare_run(db, mapping, meta.rid, meta.jid, plan)
    digest = plan.rows[0].identity_digest
    with pytest.raises(MappingError):
        await read_missing_identity_material(db, mapping, (digest,), master)
    await commit_batch(
        db,
        mapping,
        meta.rid,
        meta.jid,
        plan,
        plan.rows,
        (ItemOutcome(0, "created", uuid4(), 1),),
        digest,
        master_key=master,
        retain_identity=True,
    )
    assert await read_missing_identity_material(db, mapping, (digest,), master) == (
        {"code": "never-display-this"},
    )
    assert await read_missing_identity_material(db, mapping, (), master) == ()
    mat = seal_identity(ring, mapping.spec, plan.rows[0], meta.rid, meta.jid)
    assert "never-display-this" not in repr(mat)
    assert open_identity(ring, mapping.spec, mat, digest) == {"code": "never-display-this"}
    for invalid in (
        replace(mapping.spec, tenant_id=uuid4()),
        replace(mapping.spec, source_dataset_id=uuid4()),
        replace(mapping.spec, filter_sql="other"),
    ):
        with pytest.raises(MappingError, match="identity_material_unavailable"):
            open_identity(ring, invalid, mat, digest)
    wrong = replace(mat, binding=replace(mat.binding, job_id=uuid4()))
    with pytest.raises(MappingError, match="identity_material_unavailable"):
        open_identity(ring, mapping.spec, wrong, digest)
    with pytest.raises(MappingError):
        seal_identity(ring, mapping.spec, replace(plan.rows[0], data={}), meta.rid, meta.jid)
    meta.state[digest]["identity_material_version"] = None
    with pytest.raises(MappingError):
        await read_missing_identity_material(db, mapping, (digest,), master)
    with pytest.raises(MappingError, match="delete_mark_requires_existing_only_upsert"):
        await finish_none(db, mapping, meta.rid, meta.jid, plan)


@pytest.mark.asyncio
async def test_none_missing_reappearance_no_upstream_delete() -> None:
    meta = RecordedMeta()
    db = cast(Database, meta)
    old = build_plan(VM, [{"code": "old", "name": "O"}], CTX, {}).rows[0]
    meta.state[old.identity_digest] = dict(
        identity_digest=old.identity_digest,
        payload_digest=old.payload_digest,
        marked_deleted=False,
        missing_since=None,
    )
    known = {old.identity_digest: KnownState(old.payload_digest)}
    plan = build_plan(VM, [], CTX, known)
    await prepare_run(db, VM, meta.rid, meta.jid, plan)
    await finish_none(db, VM, meta.rid, meta.jid, plan)
    assert meta.state[old.identity_digest]["missing_since"] == "synthetic"
    meta.run.update(status="running", source_fingerprint=None, checkpoint=None)
    reappear = build_plan(VM, [{"code": "old", "name": "O"}], CTX, known)
    await prepare_run(db, VM, meta.rid, meta.jid, reappear)
    await finish_none(db, VM, meta.rid, meta.jid, reappear)
    assert meta.state[old.identity_digest]["missing_since"] is None
