"""Actual locked local DuckLake append witness; no production sync registration."""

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
    append_reserved_chunk,
    capture_unique_raw_target,
    latest_append_witness,
)
from datafoundation.pipeline.sync_cursor import CursorInvalid, parse_cursor, plan_window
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


def test_native_append_rollback_witness_and_replay(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    meta: MetaDb = request.getfixturevalue("migrated_db")
    ext = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions")).resolve()
    if not ext.is_dir():
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("locked native lake extension fixture missing")
        pytest.skip("locked native lake extension fixture missing")
    master = Secret(random_key())
    tenant, b, c = (uuid4() for _ in range(3))
    identity = LakeCatalogIdentity(tenant)
    settings = _settings(meta, master)
    for area in ("lake", "files"):
        (tmp_path / area / str(tenant)).mkdir(parents=True, mode=0o700)
    definition = define(
        {
            "target_name": "orders",
            "mode": "incremental",
            "cursor": {"column": "id", "initial_value": 0},
            "chunk_rows": 10_000,
        },
        entry=replace(ENTRY, dataset=replace(ENTRY.dataset, tenant_id=tenant)),
        owner=replace(PRINCIPAL, tenant_id=tenant),
    )
    initial = definition.initial_window
    assert initial is not None
    sync_id, run_id, dataset_id = uuid4(), uuid4(), uuid4()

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
                    "CREATE TABLE lake.raw.orders(id BIGINT,amount DECIMAL(12,2) NOT NULL, "
                    "_df_loaded_at TIMESTAMPTZ,_df_run_id UUID)"
                )
                target = capture_unique_raw_target(
                    con, tenant_id=tenant, dataset_id=dataset_id, name="orders"
                )
                before = con.execute(
                    "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                ).fetchone()
                assert (
                    append_reserved_chunk(
                        con,
                        target,
                        definition,
                        initial,
                        (),
                        sync_id=sync_id,
                        run_id=run_id,
                        chunk=1,
                        next_value=None,
                        eof=True,
                    )
                    is None
                )
                with pytest.raises(LakeAppendInvalid):
                    append_reserved_chunk(
                        con,
                        target,
                        definition,
                        initial,
                        ((True, Decimal("1.00")),),
                        sync_id=sync_id,
                        run_id=run_id,
                        chunk=1,
                        next_value=None,
                        eof=True,
                    )
                with pytest.raises(CursorInvalid):
                    append_reserved_chunk(
                        con,
                        target,
                        definition,
                        initial,
                        ((1, Decimal("2.00")), (1, Decimal("3.00"))),
                        sync_id=sync_id,
                        run_id=run_id,
                        chunk=1,
                        next_value=None,
                        eof=True,
                    )
                # One already executed parameter group followed by a native
                # NOT NULL failure. The transaction must preserve all rows.
                bad = tuple((i, Decimal("1.00")) for i in range(1, 257)) + ((257, None),)
                with pytest.raises(LakeAppendInvalid):
                    append_reserved_chunk(
                        con,
                        target,
                        definition,
                        initial,
                        bad,
                        sync_id=sync_id,
                        run_id=run_id,
                        chunk=1,
                        next_value=None,
                        eof=True,
                    )
                assert con.execute("SELECT count(*) FROM lake.raw.orders").fetchone() == (0,)
                assert (
                    con.execute(
                        "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                    ).fetchone()
                    == before
                )
                assert latest_append_witness(con, target, definition, sync_id) is None
                rows: tuple[tuple[object, ...], ...] = tuple(
                    (i, Decimal("1.25")) for i in range(1, 10_001)
                )
                first = append_reserved_chunk(
                    con,
                    target,
                    definition,
                    initial,
                    rows,
                    sync_id=sync_id,
                    run_id=run_id,
                    chunk=1,
                    next_value=parse_cursor("integer", 10_001),
                    eof=False,
                )
                assert first is not None and first.commit.complete is False
                assert first.commit.checkpoint.encoded() == "10000"
                assert latest_append_witness(con, target, definition, sync_id) == first
                assert con.execute(
                    "SELECT count(*),sum(amount),count(DISTINCT _df_run_id) FROM lake.raw.orders"
                ).fetchone() == (10_000, Decimal("12500.00"), 1)
                # Identical old run/chunk must not replay even after a lost meta writeback.
                with pytest.raises(LakeAppendInvalid):
                    append_reserved_chunk(
                        con,
                        target,
                        definition,
                        initial,
                        rows,
                        sync_id=sync_id,
                        run_id=run_id,
                        chunk=1,
                        next_value=parse_cursor("integer", 10_001),
                        eof=False,
                    )
                next_window = plan_window("incremental", "integer", initial=0, previous=10_000)
                final = append_reserved_chunk(
                    con,
                    target,
                    definition,
                    next_window,
                    ((10_001, Decimal("2.00")),),
                    sync_id=sync_id,
                    run_id=run_id,
                    chunk=2,
                    next_value=None,
                    eof=True,
                )
                assert (
                    final is not None
                    and final.commit.complete
                    and final.snapshot_id > first.snapshot_id
                )
                assert latest_append_witness(con, target, definition, sync_id) == final
                assert con.execute("SELECT count(*),max(id) FROM lake.raw.orders").fetchone() == (
                    10_001,
                    10_001,
                )
                assert con.execute(
                    "SELECT count(*) FROM lake.raw.orders WHERE _df_run_id=? "
                    "AND _df_loaded_at IS NOT NULL",
                    [run_id],
                ).fetchone() == (10_001,)
                newer = plan_window("incremental", "integer", initial=0, previous=10_001)
                with pytest.raises(LakeAppendInvalid):
                    append_reserved_chunk(
                        con,
                        replace(target, table_uuid=uuid4()),
                        definition,
                        newer,
                        ((10_002, Decimal("1.00")),),
                        sync_id=sync_id,
                        run_id=uuid4(),
                        chunk=1,
                        next_value=None,
                        eof=True,
                    )
                # Other native namespace with the same logical name is not
                # guessed using DuckDB's process-local table_oid.
                con.execute("CREATE SCHEMA lake.ods")
                con.execute("CREATE TABLE lake.ods.orders(id BIGINT)")
                with pytest.raises(LakeAppendInvalid):
                    latest_append_witness(con, target, definition, sync_id)
                assert con.execute("SELECT count(*) FROM lake.ods.orders").fetchone() == (0,)
                assert con.execute("SELECT count(*) FROM lake.raw.orders").fetchone() == (10_001,)
            assert tuple((tmp_path / "lake" / str(tenant)).rglob("*.parquet"))
        finally:
            await _drop_roles(meta, identity)

    run(with_db(meta, body))
