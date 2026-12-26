"""Real reserved native merge controls, not an authorized sync job or source adapter."""

from __future__ import annotations

import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.engine.lake_mount import (
    initialize_reserved_local_lake,
    open_reserved_local_lake,
)
from datafoundation.engine.lake_sync_append import (
    LakeAppendInvalid,
    capture_unique_raw_target,
    latest_merge_witness,
    merge_reserved_chunk,
)
from datafoundation.pipeline.sync_cursor import plan_window
from datafoundation.policy.decision import ColumnSpec
from datafoundation.store import Database
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import prepare_local_lake
from datafoundation.store.lake_provision import provision_local_catalog
from tests.live.engine.test_lake_native_mount import _settings, _spec
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy, _seed
from tests.pipeline.test_sync_definition import ENTRY, PRINCIPAL, A, B, define
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, migrated_db, with_db  # noqa: F401

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_reserved_merge_deduplicates_and_keeps_newer_target(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    meta: MetaDb = request.getfixturevalue("migrated_db")
    ext = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions")).resolve()
    if not ext.is_dir():
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("locked native lake extension fixture missing")
        pytest.skip("locked native lake extension fixture missing")
    master = Secret(random_key())
    tenant, b, c, cursor_id, dataset_id, sync_id = (uuid4() for _ in range(6))
    identity = LakeCatalogIdentity(tenant)
    settings = _settings(meta, master)
    for area in ("lake", "files"):
        (tmp_path / area / str(tenant)).mkdir(parents=True, mode=0o700)
    entry = replace(
        ENTRY,
        dataset=replace(
            ENTRY.dataset,
            tenant_id=tenant,
            columns=(
                ENTRY.dataset.columns[0],
                ENTRY.dataset.columns[1],
                ColumnSpec(cursor_id, "modified", "native_modified", "BIGINT", "public"),
            ),
        ),
    )
    definition = define(
        {
            "target_name": "merged",
            "mode": "merge",
            "primary_key": ["id"],
            "cursor": {"column": "modified", "initial_value": 0, "lookback": 10},
            "chunk_rows": 10_000,
        },
        entry=entry,
        owner=replace(PRINCIPAL, tenant_id=tenant),
        eligible=frozenset({A, B, cursor_id}),
    )
    initial = definition.initial_window
    assert initial is not None

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, tenant, b, c)
        try:
            result = await provision_local_catalog(
                meta.owner_secret,
                runtime_db=db,
                master_key=master,
                tenant_id=tenant,
                explicit_operator_request=True,
            )
            assert result.status == "provisioning"
            prepared = await prepare_local_lake(
                db, settings, tenant, intent="initialize", reserved_native_test=True
            )
            await initialize_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared)
            await meta.owner_fetch(
                "UPDATE df.tenant_lake_catalogs SET status='active', "
                "provisioned_at=clock_timestamp() WHERE tenant_id=$1 RETURNING tenant_id",
                tenant,
            )
            prepared = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared) as con:
                con.execute("CREATE SCHEMA lake.raw")
                con.execute(
                    "CREATE TABLE lake.raw.merged(id BIGINT, amount DECIMAL(12,2), "
                    "modified BIGINT, "
                    "_df_loaded_at TIMESTAMPTZ, _df_run_id UUID)"
                )
                target = capture_unique_raw_target(
                    con, tenant_id=tenant, dataset_id=dataset_id, name="merged"
                )
                # Two source changes for one key, the largest cursor wins.
                first_run = uuid4()
                first = merge_reserved_chunk(
                    con,
                    target,
                    definition,
                    initial,
                    ((1, Decimal("1.00"), 1), (1, Decimal("2.00"), 2), (2, Decimal("3.00"), 3)),
                    sync_id=sync_id,
                    run_id=first_run,
                    chunk=1,
                    next_value=None,
                    eof=True,
                )
                assert (
                    first is not None
                    and first.commit.complete
                    and first.commit.checkpoint.encoded() == "3"
                )
                assert latest_merge_witness(con, target, definition, sync_id) == first
                assert con.execute(
                    "SELECT id,amount,modified FROM lake.raw.merged ORDER BY id"
                ).fetchall() == [
                    (1, Decimal("2.00"), 2),
                    (2, Decimal("3.00"), 3),
                ]
                second_window = plan_window("merge", "integer", initial=0, previous=3, lookback=10)
                second_run = uuid4()
                # A stale lookback for key1 must not roll it back; key2 is
                # updated and key3 inserted exactly once in the same native transaction.
                second = merge_reserved_chunk(
                    con,
                    target,
                    definition,
                    second_window,
                    ((1, Decimal("1.00"), 1), (2, Decimal("7.00"), 4), (3, Decimal("8.00"), 5)),
                    sync_id=sync_id,
                    run_id=second_run,
                    chunk=1,
                    next_value=None,
                    eof=True,
                )
                assert second is not None and second.commit.checkpoint.encoded() == "5"
                assert latest_merge_witness(con, target, definition, sync_id) == second
                assert con.execute(
                    "SELECT id,amount,modified FROM lake.raw.merged ORDER BY id"
                ).fetchall() == [
                    (1, Decimal("2.00"), 2),
                    (2, Decimal("7.00"), 4),
                    (3, Decimal("8.00"), 5),
                ]
                assert con.execute(
                    "SELECT _df_run_id FROM lake.raw.merged WHERE id=1"
                ).fetchone() == (first_run,)
                with pytest.raises(LakeAppendInvalid):
                    merge_reserved_chunk(
                        con,
                        target,
                        definition,
                        second_window,
                        ((2, Decimal("9.00"), 4),),
                        sync_id=sync_id,
                        run_id=second_run,
                        chunk=1,
                        next_value=None,
                        eof=True,
                    )
                current = plan_window("merge", "integer", initial=0, previous=5, lookback=10)
                before = con.execute(
                    "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                ).fetchone()
                assert (
                    merge_reserved_chunk(
                        con,
                        target,
                        definition,
                        current,
                        ((1, Decimal("0.01"), 0),),
                        sync_id=sync_id,
                        run_id=uuid4(),
                        chunk=1,
                        next_value=None,
                        eof=True,
                    )
                    is None
                )
                with pytest.raises(LakeAppendInvalid):
                    merge_reserved_chunk(
                        con,
                        target,
                        definition,
                        current,
                        ((2, Decimal("9.00"), 6), (2, Decimal("10.00"), 6)),
                        sync_id=sync_id,
                        run_id=uuid4(),
                        chunk=1,
                        next_value=None,
                        eof=True,
                    )
                with pytest.raises(LakeAppendInvalid):
                    merge_reserved_chunk(
                        con,
                        target,
                        definition,
                        current,
                        ((None, Decimal("2.00"), 6),),
                        sync_id=sync_id,
                        run_id=uuid4(),
                        chunk=1,
                        next_value=None,
                        eof=True,
                    )
                assert (
                    con.execute(
                        "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                    ).fetchone()
                    == before
                )
                assert latest_merge_witness(con, target, definition, sync_id) == second
                # A malformed later commit for this sync is never skipped to
                # obtain an old allegedly good checkpoint. Synthetic tampered
                # metadata scenario, no customer catalogue touched.
                con.execute("BEGIN")
                con.execute(
                    "INSERT INTO lake.raw.merged VALUES (4,5,6,current_timestamp,?)", [uuid4()]
                )
                con.execute(
                    "CALL lake.set_commit_message(?, ?, extra_info => ?)",
                    ["datafoundation", f"sync:{sync_id}", '{"cursor":"6"}'],
                )
                con.execute("COMMIT")
                with pytest.raises(ValueError):
                    latest_merge_witness(con, target, definition, sync_id)
        finally:
            await _drop_roles(meta, identity)

    run(with_db(meta, body))
