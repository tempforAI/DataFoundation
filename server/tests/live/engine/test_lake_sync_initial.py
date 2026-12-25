"""Actual native first creation with an authoritative complete snapshot."""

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
from datafoundation.engine.lake_sync_append import LakeAppendInvalid
from datafoundation.engine.lake_sync_initial import create_initial_full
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
