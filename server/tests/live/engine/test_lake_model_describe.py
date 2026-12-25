"""Actual reserved readonly DuckLake DESCRIBE, without executing model results."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.engine.lake_model_describe import describe_direct_model
from datafoundation.engine.lake_mount import (
    initialize_reserved_local_lake,
    open_reserved_local_lake,
    open_reserved_readonly_worker_lake,
)
from datafoundation.engine.lake_sync_append import capture_unique_raw_target
from datafoundation.pipeline.model_graph import ModelGraphInvalid
from datafoundation.pipeline.model_projection import prepare_direct_model
from datafoundation.store import Database
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import prepare_local_lake
from datafoundation.store.lake_provision import provision_local_catalog
from tests.live.engine.test_lake_native_mount import _settings, _spec
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy, _seed
from tests.pipeline.test_model_analysis import LAKE
from tests.pipeline.test_sync_definition import FEATURES, NOW, PRINCIPAL
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, migrated_db, with_db  # noqa: F401

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_native_direct_projection_schema(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    meta: MetaDb = request.getfixturevalue("migrated_db")
    ext = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions")).resolve()
    if not ext.is_dir():
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("locked native lake extension fixture missing")
        pytest.skip("locked native lake extension fixture missing")
    master = Secret(random_key())
    tenant, b, c, dataset_id = (uuid4() for _ in range(4))
    identity = LakeCatalogIdentity(tenant)
    settings = _settings(meta, master)
    for area in ("lake", "files"):
        (tmp_path / area / str(tenant)).mkdir(parents=True, mode=0o700)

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
                    "CREATE TABLE lake.raw.orders(id BIGINT,amount DECIMAL(12,2),"
                    "_df_loaded_at TIMESTAMPTZ,_df_run_id UUID)"
                )
                con.execute(
                    "INSERT INTO lake.raw.orders VALUES (1,12.99,CURRENT_TIMESTAMP,?)", [uuid4()]
                )
                target = capture_unique_raw_target(
                    con, tenant_id=tenant, dataset_id=dataset_id, name="orders"
                )
                pin = con.execute(
                    "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                ).fetchone()
                assert pin is not None and type(pin[0]) is int
            wrong_entry = replace(
                LAKE, dataset=replace(LAKE.dataset, tenant_id=tenant, id=dataset_id)
            )
            actual_entry = replace(
                wrong_entry,
                dataset=replace(
                    wrong_entry.dataset,
                    columns=tuple(
                        replace(column, physical=column.name)
                        for column in wrong_entry.dataset.columns
                    ),
                ),
            )
            owner = replace(PRINCIPAL, tenant_id=tenant)
            plan = prepare_direct_model(
                "SELECT o.id AS order_id, o.amount AS total FROM raw.orders o",
                layer="dwd",
                materialization="table",
                catalog={"raw.orders": actual_entry},
                owner=owner,
                features=FEATURES,
                grants=(),
                now=NOW,
                target=target,
                snapshot_id=pin[0],
            )
            readonly = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_readonly_worker_lake(
                _spec(tmp_path, ext, tenant), readonly
            ) as con:
                wrong_plan = prepare_direct_model(
                    "SELECT o.id AS order_id, o.amount AS total FROM raw.orders o",
                    layer="dwd",
                    materialization="table",
                    catalog={"raw.orders": wrong_entry},
                    owner=owner,
                    features=FEATURES,
                    grants=(),
                    now=NOW,
                    target=target,
                    snapshot_id=pin[0],
                )
                with pytest.raises(ModelGraphInvalid, match="model_schema_incompatible"):
                    describe_direct_model(con, wrong_plan)
                output = describe_direct_model(con, plan)
                assert tuple((o.column.name, o.actual_type) for o in output) == (
                    ("order_id", "BIGINT"),
                    ("total", "DECIMAL(12,2)"),
                )
                with pytest.raises(ModelGraphInvalid):
                    describe_direct_model(con, replace(plan, snapshot_id=pin[0] - 1))
                with pytest.raises(ModelGraphInvalid):
                    describe_direct_model(
                        con, replace(plan, target=replace(target, table_uuid=uuid4()))
                    )
        finally:
            await _drop_roles(meta, identity)

    run(with_db(meta, body))
