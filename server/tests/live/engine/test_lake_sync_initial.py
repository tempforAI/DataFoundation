"""Actual native first creation with an authoritative complete snapshot."""

from __future__ import annotations

import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from threading import Event
from uuid import UUID, uuid4

import duckdb
import pytest

from datafoundation.config import Secret
from datafoundation.engine import lake_sync_initial
from datafoundation.engine.lake_mount import (
    initialize_reserved_local_lake,
    open_reserved_local_lake,
)
from datafoundation.engine.lake_sync_append import (
    LakeAppendInvalid,
    LakeAppendUncertain,
    LakeTarget,
    capture_unique_raw_target,
)
from datafoundation.engine.lake_sync_initial import create_initial_full
from datafoundation.pipeline.sync_definition import SyncDefinition
from datafoundation.store import Database
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import prepare_local_lake
from datafoundation.store.lake_provision import provision_local_catalog
from tests.live.engine.test_lake_native_mount import _settings, _spec
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy, _seed
from tests.pipeline.test_sync_definition import ENTRY, PRINCIPAL, define
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, migrated_db, with_db  # noqa: F401

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_native_initial_full_creation_atomic_binding(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta: MetaDb = request.getfixturevalue("migrated_db")
    ext = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions")).resolve()
    if not ext.is_dir():
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("locked native lake extension fixture missing")
        pytest.skip("locked native lake extension fixture missing")
    master = Secret(random_key())
    tenant, b, c, dataset_id, sync_id, first_run = (uuid4() for _ in range(6))
    identity = LakeCatalogIdentity(tenant)
    settings = _settings(meta, master)
    for area in ("lake", "files"):
        (tmp_path / area / str(tenant)).mkdir(parents=True, mode=0o700)
    definition = define(
        {"target_name": "initial_orders", "mode": "full"},
        entry=replace(ENTRY, dataset=replace(ENTRY.dataset, tenant_id=tenant)),
        owner=replace(PRINCIPAL, tenant_id=tenant),
    )

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, tenant, b, c)
        try:
            provision = await provision_local_catalog(
                meta.owner_secret,
                runtime_db=db,
                master_key=master,
                tenant_id=tenant,
                explicit_operator_request=True,
            )
            assert provision.status == "provisioning"
            prepared = await prepare_local_lake(
                db, settings, tenant, intent="initialize", reserved_native_test=True
            )
            await initialize_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared)
            await meta.owner_fetch(
                "UPDATE df.tenant_lake_catalogs SET status='active',"
                "provisioned_at=clock_timestamp() WHERE tenant_id=$1 RETURNING tenant_id",
                tenant,
            )
            prepared = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared) as con:
                con.execute("CREATE SCHEMA lake.raw")
                rows = ((1, Decimal("12.99")), (2, Decimal("22.99")))
                snapshot_before = con.execute(
                    "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                ).fetchone()
                cancel = Event()
                cancel.set()
                cancelled_def = replace(definition, target_name="cancelled_orders")

                def attempt_cancelled() -> None:
                    trial_sync = uuid4()
                    with pytest.raises(LakeAppendInvalid):
                        create_initial_full(
                            con,
                            cancelled_def,
                            rows,
                            dataset_id=uuid4(),
                            sync_id=trial_sync,
                            run_id=uuid4(),
                            eof=True,
                            cancel=cancel,
                        )
                    assert (
                        con.execute(
                            "SELECT 1 FROM duckdb_tables() WHERE database_name='lake' "
                            "AND table_name='cancelled_orders'"
                        ).fetchall()
                        == []
                    )
                    assert (
                        con.execute(
                            "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                        ).fetchone()
                        == snapshot_before
                    )
                    assert con.execute(
                        "SELECT count(*) FROM ducklake_snapshots('lake') WHERE commit_message=?",
                        [f"sync-init:{trial_sync}"],
                    ).fetchone() == (0,)

                attempt_cancelled()
                cancel.clear()
                observed_rows: list[int] = []
                real_insert = lake_sync_initial._insert

                def after_real_insert(
                    native: duckdb.DuckDBPyConnection,
                    trial_definition: SyncDefinition,
                    trial_rows: tuple[tuple[object, ...], ...],
                    trial_run: UUID,
                    signal: Event | None,
                ) -> None:
                    assert signal is cancel
                    real_insert(native, trial_definition, trial_rows, trial_run, signal)
                    actual = native.execute(
                        "SELECT count(*) FROM lake.raw.cancelled_orders"
                    ).fetchone()
                    assert actual is not None and type(actual[0]) is int
                    observed_rows.append(actual[0])
                    cancel.set()

                # Test-only deterministic observation after real native DML, before
                # commit. The product has no injected callback or simulated SQL.
                with monkeypatch.context() as patch:
                    patch.setattr(lake_sync_initial, "_insert", after_real_insert)
                    attempt_cancelled()
                assert observed_rows == [2]
                cancel.clear()
                result = create_initial_full(
                    con,
                    definition,
                    rows,
                    dataset_id=dataset_id,
                    sync_id=sync_id,
                    run_id=first_run,
                    eof=True,
                )
                assert result.commit.current_rows == 2
                assert result.target.dataset_id == dataset_id
                assert result.target.name == "initial_orders"
                assert con.execute(
                    "SELECT id,amount,_df_run_id FROM lake.raw.initial_orders ORDER BY id"
                ).fetchall() == [(1, Decimal("12.99"), first_run), (2, Decimal("22.99"), first_run)]
                with pytest.raises(LakeAppendInvalid):
                    create_initial_full(
                        con,
                        definition,
                        (),
                        dataset_id=uuid4(),
                        sync_id=uuid4(),
                        run_id=uuid4(),
                        eof=True,
                    )
                assert con.execute("SELECT count(*) FROM lake.raw.initial_orders").fetchone() == (
                    2,
                )
                empty_def = replace(definition, target_name="empty_orders")
                before = con.execute(
                    "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                ).fetchone()
                with pytest.raises(LakeAppendInvalid):
                    create_initial_full(
                        con,
                        empty_def,
                        ((1, Decimal("1.00")),),
                        dataset_id=uuid4(),
                        sync_id=uuid4(),
                        run_id=uuid4(),
                        eof=False,
                    )
                assert (
                    con.execute(
                        "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                    ).fetchone()
                    == before
                )
                empty = create_initial_full(
                    con,
                    empty_def,
                    (),
                    dataset_id=uuid4(),
                    sync_id=uuid4(),
                    run_id=uuid4(),
                    eof=True,
                )
                assert empty.commit.current_rows == 0
                assert empty.snapshot_id > result.snapshot_id
                assert con.execute("SELECT count(*) FROM lake.raw.empty_orders").fetchone() == (0,)
                # Once COMMIT has actually returned, a signal must not cause a
                # fictitious rollback. The primitive may retain a true late
                # witness; the owning monitor still denies authorized output.
                late_def = replace(definition, target_name="late_orders")
                late_dataset, late_sync, late_run = uuid4(), uuid4(), uuid4()
                capture = capture_unique_raw_target
                observed_snapshots: list[int] = []

                def signal_after_commit(
                    native: duckdb.DuckDBPyConnection,
                    *,
                    tenant_id: UUID,
                    dataset_id: UUID,
                    name: str,
                ) -> LakeTarget:
                    actual = native.execute("FROM lake.last_committed_snapshot()").fetchone()
                    assert actual is not None and type(actual[0]) is int
                    observed_snapshots.append(actual[0])
                    cancel.set()
                    return capture(native, tenant_id=tenant_id, dataset_id=dataset_id, name=name)

                with monkeypatch.context() as patch:
                    patch.setattr(
                        lake_sync_initial, "capture_unique_raw_target", signal_after_commit
                    )
                    late = create_initial_full(
                        con,
                        late_def,
                        rows,
                        dataset_id=late_dataset,
                        sync_id=late_sync,
                        run_id=late_run,
                        eof=True,
                        cancel=cancel,
                    )
                assert cancel.is_set()
                assert observed_snapshots == [late.snapshot_id]
                assert late.snapshot_id > empty.snapshot_id
                assert late.commit.current_rows == 2 and late.commit.run_id == late_run
                assert con.execute("SELECT count(*) FROM lake.raw.late_orders").fetchone() == (2,)
                cancel.clear()
                late_error_def = replace(definition, target_name="late_error_orders")
                late_error_sync = uuid4()

                def fail_after_commit(
                    native: duckdb.DuckDBPyConnection,
                    *,
                    tenant_id: UUID,
                    dataset_id: UUID,
                    name: str,
                ) -> LakeTarget:
                    # Actual first observation after COMMIT, then a controlled
                    # test-only inability to obtain the complete witness.
                    signal_after_commit(
                        native, tenant_id=tenant_id, dataset_id=dataset_id, name=name
                    )
                    raise RuntimeError("synthetic postcommit witness failure")

                with monkeypatch.context() as patch:
                    patch.setattr(lake_sync_initial, "capture_unique_raw_target", fail_after_commit)
                    with pytest.raises(LakeAppendUncertain):
                        create_initial_full(
                            con,
                            late_error_def,
                            rows,
                            dataset_id=uuid4(),
                            sync_id=late_error_sync,
                            run_id=uuid4(),
                            eof=True,
                            cancel=cancel,
                        )
                assert cancel.is_set()
                assert len(observed_snapshots) == 2
                assert observed_snapshots[1] > late.snapshot_id
                assert con.execute(
                    "SELECT snapshot_id FROM ducklake_snapshots('lake') WHERE commit_message=?",
                    [f"sync-init:{late_error_sync}"],
                ).fetchall() == [(observed_snapshots[1],)]
                assert con.execute(
                    "SELECT count(*) FROM lake.raw.late_error_orders"
                ).fetchone() == (2,)
                cancel.clear()
                con.execute("CREATE VIEW lake.raw.conflict_orders AS SELECT 1 AS id")
                with pytest.raises(LakeAppendInvalid):
                    create_initial_full(
                        con,
                        replace(definition, target_name="conflict_orders"),
                        (),
                        dataset_id=uuid4(),
                        sync_id=uuid4(),
                        run_id=uuid4(),
                        eof=True,
                    )
                assert con.execute("SELECT id FROM lake.raw.conflict_orders").fetchone() == (1,)
        finally:
            await _drop_roles(meta, identity)

    run(with_db(meta, body))
