"""Actual native bounded full replacement and rollback, no source/job registration."""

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
from datafoundation.engine.lake_sync_append import LakeAppendInvalid, capture_unique_raw_target
from datafoundation.engine.lake_sync_full import latest_full_witness, replace_reserved_full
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


def test_native_full_replacement_preserves_previous_version(
    request: pytest.FixtureRequest, tmp_path: Path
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
        {"target_name": "full_table", "mode": "full"},
        entry=replace(ENTRY, dataset=replace(ENTRY.dataset, tenant_id=tenant)),
        owner=replace(PRINCIPAL, tenant_id=tenant),
    )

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
                "UPDATE df.tenant_lake_catalogs SET status='active',"
                "provisioned_at=clock_timestamp() WHERE tenant_id=$1 RETURNING tenant_id",
                tenant,
            )
            prepared = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared) as con:
                con.execute("CREATE SCHEMA lake.raw")
                con.execute(
                    "CREATE TABLE lake.raw.full_table(id BIGINT,amount DECIMAL(12,2) NOT NULL,"
                    "_df_loaded_at TIMESTAMPTZ,_df_run_id UUID)"
                )
                target = capture_unique_raw_target(
                    con, tenant_id=tenant, dataset_id=dataset_id, name="full_table"
                )
                assert (
                    replace_reserved_full(
                        con, target, definition, (), sync_id=sync_id, run_id=uuid4(), eof=True
                    )
                    is None
                )
                with pytest.raises(LakeAppendInvalid):
                    replace_reserved_full(
                        con,
                        target,
                        definition,
                        ((1, Decimal("1.00")),),
                        sync_id=sync_id,
                        run_id=uuid4(),
                        eof=False,
                    )
                first = replace_reserved_full(
                    con,
                    target,
                    definition,
                    tuple((i, Decimal("1.25")) for i in range(1, 31)),
                    sync_id=sync_id,
                    run_id=first_run,
                    eof=True,
                )
                assert (
                    first is not None
                    and first.commit.previous_rows == 0
                    and first.commit.current_rows == 30
                )
                assert latest_full_witness(con, target, definition, sync_id) == first
                before = con.execute(
                    "SELECT count(*),sum(id),sum(amount) FROM lake.raw.full_table"
                ).fetchone()
                assert before == (30, 465, Decimal("37.50"))
                # DELETE and the complete first bound parameter group execute;
                # the next group triggers a real native NOT NULL violation.
                bad = tuple((i, Decimal("1.00")) for i in range(1, 257)) + ((257, None),)
                with pytest.raises(LakeAppendInvalid):
                    replace_reserved_full(
                        con, target, definition, bad, sync_id=sync_id, run_id=uuid4(), eof=True
                    )
                assert (
                    con.execute(
                        "SELECT count(*),sum(id),sum(amount) FROM lake.raw.full_table"
                    ).fetchone()
                    == before
                )
                assert latest_full_witness(con, target, definition, sync_id) == first
                with pytest.raises(LakeAppendInvalid):
                    replace_reserved_full(
                        con,
                        target,
                        definition,
                        ((1, Decimal("2.00")),),
                        sync_id=sync_id,
                        run_id=first_run,
                        eof=True,
                    )
                second_run = uuid4()
                second = replace_reserved_full(
                    con,
                    target,
                    definition,
                    ((50, Decimal("2.00")), (51, Decimal("3.00"))),
                    sync_id=sync_id,
                    run_id=second_run,
                    eof=True,
                )
                assert (
                    second is not None
                    and second.commit.previous_rows == 30
                    and second.commit.current_rows == 2
                )
                assert con.execute(
                    "SELECT id,amount,_df_run_id FROM lake.raw.full_table ORDER BY id"
                ).fetchall() == [
                    (50, Decimal("2.00"), second_run),
                    (51, Decimal("3.00"), second_run),
                ]
                final = replace_reserved_full(
                    con, target, definition, (), sync_id=sync_id, run_id=uuid4(), eof=True
                )
                assert (
                    final is not None
                    and final.commit.previous_rows == 2
                    and final.commit.current_rows == 0
                )
                assert con.execute("SELECT count(*) FROM lake.raw.full_table").fetchone() == (0,)
                assert (
                    replace_reserved_full(
                        con, target, definition, (), sync_id=sync_id, run_id=uuid4(), eof=True
                    )
                    is None
                )
                assert latest_full_witness(con, target, definition, sync_id) == final
        finally:
            await _drop_roles(meta, identity)

    run(with_db(meta, body))
